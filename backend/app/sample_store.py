"""样本登记的存储路由：切换前读旧 JSON 台账，切换后读逐记录表。

路由判断与写入放在同一个 ``BEGIN IMMEDIATE`` 事务里：切换（cutover）在
迁移管理器的原子事务中把 ``migration_state.phase`` 翻成 ``cutover``，
此后样本的每一次登记/动作都在同一把写锁下看到新相位，不会出现“旧路径已
停写、新路径还没接上”的缝隙。

在 ``not_started / copying / paused / copied / rolled_back`` 相位下，
读取与写入都仍以 ``modules`` 表里的整份 JSON 台账为准；``sample_records``
只是迁移副本。因此复制一半、中止或回滚时，哪怕逐记录表为空或只有部分行，
应用看到的也始终是完整的原台账，绝不会把“缺副本”解释成“空台账”。
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from typing import Any, Iterator

from app.store import Store, store as global_store

SAMPLE_MODULE = "sample"
CUTOVER_PHASE = "cutover"


class SampleWriteSession:
    """一次样本写事务内的快照与持久化操作。"""

    def __init__(self, db: sqlite3.Connection, phase: str):
        self.db = db
        self.phase = phase
        self._legacy_rows: list[dict[str, Any]] | None = None
        self._legacy_dirty = False

    @property
    def on_records_table(self) -> bool:
        return self.phase == CUTOVER_PHASE

    def rows(self) -> list[dict[str, Any]]:
        """返回事务内的记录快照（全新 dict，调用方可以安全修改）。"""
        if self.on_records_table:
            return [
                json.loads(payload)
                for (payload,) in self.db.execute(
                    "SELECT data FROM sample_records ORDER BY id"
                )
            ]
        if self._legacy_rows is None:
            self._legacy_rows = Store.read(self.db, SAMPLE_MODULE)
        # 返回副本，避免服务层修改与内部列表别名耦合。
        return [dict(row) for row in self._legacy_rows]

    def get(self, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows():
            if int(row.get("id", -1)) == int(entry_id):
                return row
        return None

    def next_id(self) -> int:
        return max((int(row.get("id", 0)) for row in self.rows()), default=0) + 1

    def save_entry(self, entry: dict[str, Any]) -> None:
        """插入或更新一条样本记录（按原始数字 id 幂等）。"""
        entry_id = int(entry["id"])
        payload = json.dumps(entry, ensure_ascii=False)
        code = entry.get("样本编号")
        status = entry.get("status")
        if self.on_records_table:
            self.db.execute(
                """
                INSERT INTO sample_records (id, code, status, data, row_hash, updated_at)
                VALUES (?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(id) DO UPDATE SET
                    code=excluded.code,
                    status=excluded.status,
                    data=excluded.data,
                    row_hash=excluded.row_hash,
                    updated_at=datetime('now')
                """,
                (entry_id, code, status, payload, _hash(payload)),
            )
        else:
            # 旧台账是整份 JSON：把改动落到事务内快照，提交时整体写回。
            if self._legacy_rows is None:
                self._legacy_rows = Store.read(self.db, SAMPLE_MODULE)
            for index, row in enumerate(self._legacy_rows):
                if int(row.get("id", -1)) == entry_id:
                    self._legacy_rows[index] = entry
                    break
            else:
                self._legacy_rows.append(entry)
            self._legacy_dirty = True

    def flush_legacy(self) -> None:
        if not self.on_records_table and self._legacy_dirty and self._legacy_rows is not None:
            self.db.execute(
                "UPDATE modules SET records=? WHERE name=?",
                (json.dumps(self._legacy_rows, ensure_ascii=False), SAMPLE_MODULE),
            )


def _hash(payload: str) -> str:
    import hashlib

    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class SampleRecordGateway:
    """样本模块的逐记录/旧台账双路由网关。"""

    def __init__(self, store: Store):
        self.store = store

    def phase(self) -> str:
        with self.store.connect() as db:
            row = db.execute(
                "SELECT phase FROM migration_state WHERE module=?", (SAMPLE_MODULE,)
            ).fetchone()
        return row[0] if row else "not_started"

    def rows(self) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            phase_row = db.execute(
                "SELECT phase FROM migration_state WHERE module=?", (SAMPLE_MODULE,)
            ).fetchone()
            phase = phase_row[0] if phase_row else "not_started"
            if phase == CUTOVER_PHASE:
                return [
                    json.loads(payload)
                    for (payload,) in db.execute(
                        "SELECT data FROM sample_records ORDER BY id"
                    )
                ]
            return Store.read(db, SAMPLE_MODULE)

    def get(self, entry_id: int) -> dict[str, Any] | None:
        return next(
            (row for row in self.rows() if int(row.get("id", -1)) == int(entry_id)),
            None,
        )

    @contextmanager
    def write_session(self) -> Iterator[SampleWriteSession]:
        conn = self.store.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            phase_row = conn.execute(
                "SELECT phase FROM migration_state WHERE module=?", (SAMPLE_MODULE,)
            ).fetchone()
            phase = phase_row[0] if phase_row else "not_started"
            session = SampleWriteSession(conn, phase)
            try:
                yield session
                session.flush_legacy()
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            conn.close()


#: 服务注册表与路由使用的全局网关，绑定全局 Store（路径由 WORKBENCH_DB 决定）。
sample_gateway = SampleRecordGateway(global_store)
