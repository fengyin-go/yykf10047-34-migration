"""样本登记：从 ``modules`` 里的整份 JSON 台账在线迁移到 ``sample_records`` 逐记录存储。

设计要点（对应上线迁移的验收要求）：

* **原身份保持**：逐记录表主键就是旧记录的数字 ``id``，整条原 JSON 存入
  ``data``，原字段、``status``、``pending``、``abnormal`` 原样可回查。
* **在线复制 + 回执检查点**：每条记录独立事务复制并写入 ``migration_items``
  与回执文件；``--stop-after`` 或进程被杀都能在任意一条之后中止，重开应用
  后凭回执/状态续跑，已复制的记录不会重复（主键 UPSERT 幂等）。
* **迟到登记不丢、不重**：续跑与切换前的最终对账都会重新读取旧台账当前
  内容，复制中途新增的记录按原 id 补入；同一 id 在逐记录表只有一行。
* **原子切换**：``cutover`` 在一个 ``BEGIN IMMEDIATE`` 事务里完成最终
  补拷、逐行哈希核对和相位翻转；核对失败绝不切换。切换前所有读写仍走旧
  JSON 台账，所以部分完成/回滚时不会把残缺副本当成空台账，也不会用种子
  数据冒充真实资料（种子只 ``INSERT OR IGNORE``，从不覆盖已有台账行）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db_schema import default_db_path, ensure_schema

MODULE = "sample"

# 迁移相位（持久化在 migration_state.phase）。
PHASE_NOT_STARTED = "not_started"
PHASE_COPYING = "copying"
PHASE_PAUSED = "paused"
PHASE_COPIED = "copied"
PHASE_CUTOVER = "cutover"
PHASE_ROLLED_BACK = "rolled_back"

# 运行回执相位（migration_runs.phase 与回执 JSON.phase）。
RUN_COPYING = "copying"
RUN_PAUSED = "paused"
RUN_COPIED = "copied"
RUN_CUTOVER = "cutover"
RUN_ROLLED_BACK = "rolled_back"


class MigrationError(RuntimeError):
    """迁移前置条件或核对失败；调用方应把它作为可读的业务错误返回。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_run_id() -> str:
    return "smpl-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]


def record_hash(row: dict[str, Any]) -> str:
    payload = json.dumps(row, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def canonical_payload(row: dict[str, Any]) -> str:
    return json.dumps(row, ensure_ascii=False)


@dataclass
class Receipt:
    """迁移回执：既是数据库里的检查点，也落盘成 JSON 文件供重开后核对。"""

    receipt_version: int
    module: str
    run_id: str
    phase: str
    db_path: str
    started_at: str
    updated_at: str
    source_count: int
    copied_count: int
    target_count: int
    stop_after: int | None = None
    checkpoint_last_id: int | None = None
    receipt_path: str | None = None
    records: list[dict[str, Any]] = field(default_factory=list)
    verify: dict[str, Any] = field(default_factory=dict)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MigrationManager:
    def __init__(self, db_path: str | Path | None = None):
        self.path = Path(db_path) if db_path is not None else default_db_path()
        self.receipt_dir = self.path.parent / "migrations"
        self.stable_receipt = self.receipt_dir / f"{MODULE}-receipt.json"

    # ------------------------------------------------------------------ 连接
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _autocommit_conn(self) -> sqlite3.Connection:
        conn = self._connect()
        conn.isolation_level = None  # 显式事务，逐记录自动提交由我们控制
        return conn

    # ------------------------------------------------------------------ 读取
    def read_legacy_rows(self, db: sqlite3.Connection) -> list[dict[str, Any]]:
        """读取旧 JSON 台账当前内容；台账行缺失时拒绝迁移（不把缺失当空）。"""
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (MODULE,)
        ).fetchone()
        if row is None:
            raise MigrationError(
                f"旧库 modules 表中缺少 {MODULE} 的 JSON 台账行；"
                "拒绝在无真实来源的情况下迁移，避免把空台账/种子数据当成迁移结果"
            )
        decoded = json.loads(row[0])
        if not isinstance(decoded, list):
            raise MigrationError(f"旧库 {MODULE} 台账格式不是记录数组，无法迁移")
        return decoded

    def target_count(self, db: sqlite3.Connection) -> int:
        return int(db.execute("SELECT COUNT(*) FROM sample_records").fetchone()[0])

    def get_state(self, db: sqlite3.Connection) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT module, phase, run_id, receipt_path, started_at, updated_at, detail "
            "FROM migration_state WHERE module=?",
            (MODULE,),
        ).fetchone()
        return dict(row) if row else None

    def get_run(self, db: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT run_id, module, phase, stop_after, source_count, copied_count, "
            "receipt_json, reason, started_at, updated_at FROM migration_runs WHERE run_id=?",
            (run_id,),
        ).fetchone()
        return dict(row) if row else None

    def latest_run_id(self, db: sqlite3.Connection) -> str | None:
        row = db.execute(
            "SELECT run_id FROM migration_runs WHERE module=? ORDER BY started_at DESC, rowid DESC LIMIT 1",
            (MODULE,),
        ).fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------ 回执
    def _receipt_paths(self, run_id: str) -> tuple[Path, Path]:
        self.receipt_dir.mkdir(parents=True, exist_ok=True)
        per_run = self.receipt_dir / f"{MODULE}-receipt-{run_id}.json"
        return self.stable_receipt, per_run

    def _write_receipt_files(self, receipt: Receipt) -> str:
        stable, per_run = self._receipt_paths(receipt.run_id)
        payload = json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2)
        for path in (stable, per_run):
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, path)
        receipt.receipt_path = str(stable)
        return str(stable)

    def load_receipt(self, path: str | Path | None = None) -> dict[str, Any]:
        target = Path(path) if path else self.stable_receipt
        if not target.exists():
            raise MigrationError(f"回执文件不存在：{target}")
        return json.loads(target.read_text(encoding="utf-8"))

    def _make_receipt(
        self,
        *,
        run_id: str,
        phase: str,
        rows: list[dict[str, Any]],
        copied_count: int,
        stop_after: int | None,
        started_at: str,
        message: str,
        verify: dict[str, Any] | None = None,
        checkpoint_last_id: int | None = None,
    ) -> Receipt:
        return Receipt(
            receipt_version=1,
            module=MODULE,
            run_id=run_id,
            phase=phase,
            db_path=str(self.path),
            started_at=started_at,
            updated_at=now_iso(),
            source_count=len(rows),
            copied_count=copied_count,
            target_count=-1,  # 由调用方在有连接时回填
            stop_after=stop_after,
            checkpoint_last_id=checkpoint_last_id,
            records=[
                {
                    "id": int(row["id"]),
                    "code": row.get("样本编号"),
                    "status": row.get("status"),
                    "hash": record_hash(row),
                }
                for row in sorted(rows, key=lambda r: int(r.get("id", 0)))
            ],
            verify=verify or {},
            message=message,
        )

    def _persist_receipt(
        self,
        db: sqlite3.Connection,
        receipt: Receipt,
        *,
        run_phase: str,
        state_phase: str | None,
        reason: str | None = None,
    ) -> str:
        receipt.target_count = self.target_count(db)
        receipt_json = json.dumps(receipt.to_dict(), ensure_ascii=False)
        db.execute(
            """
            INSERT INTO migration_runs
                (run_id, module, phase, stop_after, source_count, copied_count,
                 receipt_json, reason, started_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                phase=excluded.phase,
                stop_after=excluded.stop_after,
                source_count=excluded.source_count,
                copied_count=excluded.copied_count,
                receipt_json=excluded.receipt_json,
                reason=COALESCE(excluded.reason, migration_runs.reason),
                updated_at=excluded.updated_at
            """,
            (
                receipt.run_id, MODULE, run_phase, receipt.stop_after,
                receipt.source_count, receipt.copied_count, receipt_json, reason,
                receipt.started_at, receipt.updated_at,
            ),
        )
        if state_phase is not None:
            db.execute(
                """
                INSERT INTO migration_state (module, phase, run_id, receipt_path, started_at, updated_at, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(module) DO UPDATE SET
                    phase=excluded.phase,
                    run_id=excluded.run_id,
                    receipt_path=excluded.receipt_path,
                    updated_at=excluded.updated_at,
                    detail=excluded.detail
                """,
                (
                    MODULE, state_phase, receipt.run_id, str(self.stable_receipt),
                    receipt.started_at, receipt.updated_at, receipt.message,
                ),
            )
        return self._write_receipt_files(receipt)

    # ------------------------------------------------------------------ 复制
    def _copy_one(self, db: sqlite3.Connection, run_id: str, row: dict[str, Any]) -> None:
        record_id = int(row["id"])
        payload = canonical_payload(row)
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        db.execute(
            """
            INSERT INTO sample_records (id, code, status, data, row_hash, run_id, copied_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
            ON CONFLICT(id) DO UPDATE SET
                code=excluded.code,
                status=excluded.status,
                data=excluded.data,
                row_hash=excluded.row_hash,
                run_id=excluded.run_id,
                updated_at=datetime('now')
            """,
            (record_id, row.get("样本编号"), row.get("status"), payload, digest, run_id),
        )
        db.execute(
            """
            INSERT INTO migration_items
                (run_id, module, record_id, code, source_hash, target_hash, status, copied_at)
            VALUES (?, ?, ?, ?, ?, ?, 'copied', datetime('now'))
            ON CONFLICT(run_id, module, record_id) DO UPDATE SET
                code=excluded.code,
                source_hash=excluded.source_hash,
                target_hash=excluded.target_hash,
                status='copied',
                copied_at=datetime('now')
            """,
            (run_id, MODULE, record_id, row.get("样本编号"), digest, digest),
        )

    def _verify_copy(self, db: sqlite3.Connection, rows: list[dict[str, Any]]) -> dict[str, Any]:
        matched: list[int] = []
        mismatched: list[dict[str, Any]] = []
        missing: list[int] = []
        for row in rows:
            rid = int(row["id"])
            target = db.execute(
                "SELECT data FROM sample_records WHERE id=?", (rid,)
            ).fetchone()
            if target is None:
                missing.append(rid)
                continue
            try:
                stored = json.loads(target[0])
            except json.JSONDecodeError:
                mismatched.append({"id": rid, "reason": "target_json_invalid"})
                continue
            if stored == row:
                matched.append(rid)
            else:
                mismatched.append({"id": rid, "reason": "field_value_differs"})
        return {
            "source_total": len(rows),
            "matched": len(matched),
            "matched_ids": matched,
            "missing_ids": missing,
            "mismatched": mismatched,
            "ok": not missing and not mismatched and len(matched) == len(rows),
        }

    # ------------------------------------------------------------------ 对外操作
    def status(self) -> dict[str, Any]:
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            state = self.get_state(db)
            run_id = (state or {}).get("run_id") or self.latest_run_id(db)
            run = self.get_run(db, run_id) if run_id else None
            legacy_rows: list[dict[str, Any]] | None
            try:
                legacy_rows = self.read_legacy_rows(db)
                legacy_count = len(legacy_rows)
            except MigrationError:
                legacy_count = None
            target_count = self.target_count(db)
            receipt = None
            receipt_path = (state or {}).get("receipt_path")
            if receipt_path and Path(receipt_path).exists():
                try:
                    receipt = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    receipt = None
            return {
                "ok": True,
                "module": MODULE,
                "db_path": str(self.path),
                "phase": (state or {}).get("phase", PHASE_NOT_STARTED),
                "state": state,
                "latest_run": {
                    k: run[k] for k in ("run_id", "phase", "source_count", "copied_count", "reason", "updated_at")
                } if run else None,
                "counts": {
                    "legacy_json": legacy_count,
                    "per_record_table": target_count,
                },
                "receipt_path": receipt_path or (str(self.stable_receipt) if self.stable_receipt.exists() else None),
                "receipt": receipt,
            }
        finally:
            db.close()

    def start_run(
        self,
        *,
        stop_after: int | None = None,
        delay: float = 0.0,
        run_id: str | None = None,
        reason: str | None = None,
    ) -> Receipt:
        """开始一轮（或重新开始）复制；``stop_after`` 复制够 N 条后干净中止。"""
        if stop_after is not None and stop_after < 0:
            raise MigrationError("stop_after 不能为负数")
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            state = self.get_state(db)
            if state and state["phase"] == PHASE_CUTOVER:
                raise MigrationError(
                    "sample 已完成切换（cutover），逐记录表已是正式存储；"
                    "如需回到旧 JSON 台账请先执行 rollback"
                )
            rows = self.read_legacy_rows(db)
            run_id = run_id or new_run_id()
            started_at = now_iso()
            copied = 0
            last_id: int | None = None
            receipt = self._make_receipt(
                run_id=run_id, phase=RUN_COPYING, rows=rows, copied_count=0,
                stop_after=stop_after, started_at=started_at,
                message="迁移复制开始：旧 JSON 台账 → sample_records 逐记录",
            )
            self._persist_receipt(
                db, receipt, run_phase=RUN_COPYING, state_phase=PHASE_COPYING,
                reason=reason,
            )

            ordered = sorted(rows, key=lambda r: int(r.get("id", 0)))
            paused = False
            for row in ordered:
                if stop_after is not None and copied >= stop_after:
                    paused = True
                    break
                if delay:
                    time.sleep(delay)
                self._copy_one(db, run_id, row)  # autocommit：每条立即落盘
                copied += 1
                last_id = int(row["id"])
                receipt = self._make_receipt(
                    run_id=run_id, phase=RUN_COPYING, rows=rows, copied_count=copied,
                    stop_after=stop_after, started_at=started_at,
                    message=f"已复制 {copied}/{len(rows)} 条（最后 id={last_id}）",
                    checkpoint_last_id=last_id,
                )
                # 运行中也持续刷新回执主表/文件，进程被杀后回执停在最后一条。
                self._persist_receipt(
                    db, receipt, run_phase=RUN_COPYING, state_phase=PHASE_COPYING,
                    reason=reason,
                )

            if paused:
                receipt = self._make_receipt(
                    run_id=run_id, phase=RUN_PAUSED, rows=rows, copied_count=copied,
                    stop_after=stop_after, started_at=started_at,
                    message=f"按 stop_after={stop_after} 在复制 {copied} 条后中止，可凭回执 resume",
                    checkpoint_last_id=last_id,
                    verify=self._verify_copy(db, ordered[:copied]),
                )
                self._persist_receipt(
                    db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                    reason=reason or "stop_after",
                )
            else:
                verify = self._verify_copy(db, rows)
                if not verify["ok"]:
                    receipt = self._make_receipt(
                        run_id=run_id, phase=RUN_PAUSED, rows=rows, copied_count=copied,
                        stop_after=stop_after, started_at=started_at,
                        message="复制后核对未通过，保持暂停，不允许切换",
                        checkpoint_last_id=last_id, verify=verify,
                    )
                    self._persist_receipt(
                        db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                        reason="verify_failed",
                    )
                    raise MigrationError(f"复制核对失败：{verify}")
                receipt = self._make_receipt(
                    run_id=run_id, phase=RUN_COPIED, rows=rows, copied_count=copied,
                    stop_after=stop_after, started_at=started_at,
                    message=f"全部 {len(rows)} 条复制并核对一致，等待 cutover 切换",
                    checkpoint_last_id=last_id, verify=verify,
                )
                self._persist_receipt(
                    db, receipt, run_phase=RUN_COPIED, state_phase=PHASE_COPIED,
                    reason=reason,
                )
            return receipt
        finally:
            db.close()

    def resolve_run_id(
        self,
        db: sqlite3.Connection,
        *,
        run_id: str | None = None,
        receipt_path: str | Path | None = None,
    ) -> str:
        if run_id:
            if self.get_run(db, run_id) is None:
                raise MigrationError(f"回执/运行不存在：run_id={run_id}")
            return run_id
        if receipt_path:
            data = json.loads(Path(receipt_path).read_text(encoding="utf-8"))
            rid = data.get("run_id")
            if not rid or self.get_run(db, rid) is None:
                raise MigrationError(f"回执文件无法对应到迁移运行：{receipt_path}")
            return rid
        rid = self.latest_run_id(db)
        if not rid:
            raise MigrationError("还没有任何迁移运行，请先执行 run")
        return rid

    def resume(
        self,
        *,
        run_id: str | None = None,
        receipt_path: str | Path | None = None,
        stop_after: int | None = None,
    ) -> Receipt:
        """凭回执/检查点续跑：重新扫描旧台账，补拷迟到记录并幂等去重。"""
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            rid = self.resolve_run_id(db, run_id=run_id, receipt_path=receipt_path)
            run = self.get_run(db, rid)
            state = self.get_state(db)
            if state and state["phase"] == PHASE_CUTOVER:
                raise MigrationError("sample 已切换完成，无需 resume")
            rows = self.read_legacy_rows(db)  # 关键：取最新台账，包含复制途中的新登记
            started_at = run["started_at"] or now_iso()
            self._persist_receipt(
                db,
                self._make_receipt(
                    run_id=rid, phase=RUN_COPYING, rows=rows,
                    copied_count=int(run["copied_count"] or 0),
                    stop_after=stop_after, started_at=started_at,
                    message="凭回执续跑：重新对账旧台账并补拷缺失/变化记录",
                ),
                run_phase=RUN_COPYING, state_phase=PHASE_COPYING,
            )

            processed = 0
            last_id: int | None = None
            paused = False
            for row in sorted(rows, key=lambda r: int(r.get("id", 0))):
                if stop_after is not None and processed >= stop_after:
                    paused = True
                    break
                self._copy_one(db, rid, row)
                processed += 1
                last_id = int(row["id"])

            # 该运行已核对一致的不同源记录数（用于回执计数）。
            verify = self._verify_copy(db, rows)
            copied_distinct = len(verify["matched_ids"]) if verify["ok"] else int(run["copied_count"] or 0)
            if paused:
                receipt = self._make_receipt(
                    run_id=rid, phase=RUN_PAUSED, rows=rows,
                    copied_count=copied_distinct, stop_after=stop_after,
                    started_at=started_at,
                    message=f"续跑按 stop_after={stop_after} 再次中止，可继续 resume",
                    checkpoint_last_id=last_id, verify=verify,
                )
                self._persist_receipt(
                    db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                    reason="resume_stop_after",
                )
                return receipt
            if not verify["ok"]:
                receipt = self._make_receipt(
                    run_id=rid, phase=RUN_PAUSED, rows=rows,
                    copied_count=copied_distinct, stop_after=stop_after,
                    started_at=started_at, message="续跑后核对未通过，保持暂停",
                    checkpoint_last_id=last_id, verify=verify,
                )
                self._persist_receipt(
                    db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                    reason="verify_failed",
                )
                raise MigrationError(f"续跑核对失败：{verify}")
            receipt = self._make_receipt(
                run_id=rid, phase=RUN_COPIED, rows=rows, copied_count=copied_distinct,
                stop_after=stop_after, started_at=started_at,
                message=f"续跑完成：旧台账 {len(rows)} 条与逐记录表全部一致，等待 cutover",
                checkpoint_last_id=last_id, verify=verify,
            )
            self._persist_receipt(
                db, receipt, run_phase=RUN_COPIED, state_phase=PHASE_COPIED,
            )
            return receipt
        finally:
            db.close()

    def abort(self, *, run_id: str | None = None, reason: str = "manual_abort") -> Receipt:
        """把当前运行/状态置为暂停并刷新回执；数据与检查点原样保留。"""
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            rid = self.resolve_run_id(db, run_id=run_id)
            run = self.get_run(db, rid)
            rows = self.read_legacy_rows(db)
            verify = self._verify_copy(db, rows)
            receipt = self._make_receipt(
                run_id=rid, phase=RUN_PAUSED, rows=rows,
                copied_count=len(verify["matched_ids"]), stop_after=run["stop_after"],
                started_at=run["started_at"] or now_iso(),
                message=f"迁移已中止（{reason}）：旧台账仍为正式数据，可凭回执 resume",
                verify=verify,
            )
            self._persist_receipt(
                db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                reason=reason,
            )
            return receipt
        finally:
            db.close()

    def rollback(self, *, purge_target: bool = False, reason: str = "manual_rollback") -> Receipt:
        """回到旧 JSON 台账为正式存储的相位；默认保留逐记录副本与回执备查。"""
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            state = self.get_state(db)
            if state is None:
                raise MigrationError("尚未发生迁移，无需回滚")
            rid = state.get("run_id") or self.latest_run_id(db)
            run = self.get_run(db, rid) if rid else None
            rows = self.read_legacy_rows(db)
            if purge_target:
                db.execute("DELETE FROM sample_records")
            receipt = self._make_receipt(
                run_id=rid or new_run_id(), phase=RUN_ROLLED_BACK, rows=rows,
                copied_count=0, stop_after=run["stop_after"] if run else None,
                started_at=(run["started_at"] if run else now_iso()) or now_iso(),
                message=f"已回滚到旧 JSON 台账（purge_target={purge_target}，原因：{reason}）",
                verify={"purge_target": purge_target},
            )
            self._persist_receipt(
                db, receipt, run_phase=RUN_ROLLED_BACK, state_phase=PHASE_ROLLED_BACK,
                reason=reason,
            )
            return receipt
        finally:
            db.close()

    def cutover(self, *, run_id: str | None = None) -> Receipt:
        """原子切换：最终补拷 → 逐行核对 → 相位翻为 cutover（同一事务）。"""
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            state = self.get_state(db)
            if state and state["phase"] == PHASE_CUTOVER:
                raise MigrationError("sample 已经处于 cutover 相位，请勿重复切换")
            rid = run_id or (state or {}).get("run_id") or self.latest_run_id(db) or new_run_id()
            run = self.get_run(db, rid)
            started_at = (run["started_at"] if run else None) or now_iso()

            # 显式写事务：与应用侧旧台账写事务互斥，保证“最后一笔”不丢。
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = self.read_legacy_rows(db)  # 事务内最新已提交内容
                for row in sorted(rows, key=lambda r: int(r.get("id", 0))):
                    self._copy_one(db, rid, row)
                verify = self._verify_copy(db, rows)
                if not verify["ok"]:
                    db.rollback()
                    receipt = self._make_receipt(
                        run_id=rid, phase=RUN_PAUSED, rows=rows,
                        copied_count=len(verify["matched_ids"]), stop_after=None,
                        started_at=started_at,
                        message="切换前核对失败，已回滚切换事务，仍使用旧台账",
                        verify=verify,
                    )
                    self._persist_receipt(
                        db, receipt, run_phase=RUN_PAUSED, state_phase=PHASE_PAUSED,
                        reason="cutover_verify_failed",
                    )
                    raise MigrationError(f"切换核对失败，未执行切换：{verify}")

                receipt = self._make_receipt(
                    run_id=rid, phase=RUN_CUTOVER, rows=rows,
                    copied_count=len(rows), stop_after=None, started_at=started_at,
                    message=f"切换完成：{len(rows)} 条样本已由 sample_records 逐记录存储接管",
                    verify=verify,
                    checkpoint_last_id=max((int(r["id"]) for r in rows), default=None),
                )
                receipt.target_count = self.target_count(db)
                receipt_json = json.dumps(receipt.to_dict(), ensure_ascii=False)
                db.execute(
                    """
                    INSERT INTO migration_runs
                        (run_id, module, phase, stop_after, source_count, copied_count,
                         receipt_json, reason, started_at, updated_at)
                    VALUES (?, ?, 'cutover', NULL, ?, ?, ?, 'cutover', ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        phase='cutover', source_count=excluded.source_count,
                        copied_count=excluded.copied_count, receipt_json=excluded.receipt_json,
                        reason='cutover', updated_at=excluded.updated_at
                    """,
                    (rid, MODULE, len(rows), len(rows), receipt_json,
                     started_at, receipt.updated_at),
                )
                db.execute(
                    """
                    INSERT INTO migration_state (module, phase, run_id, receipt_path, started_at, updated_at, detail)
                    VALUES (?, 'cutover', ?, ?, ?, ?, ?)
                    ON CONFLICT(module) DO UPDATE SET
                        phase='cutover', run_id=excluded.run_id,
                        receipt_path=excluded.receipt_path, updated_at=excluded.updated_at,
                        detail=excluded.detail
                    """,
                    (MODULE, rid, str(self.stable_receipt), started_at,
                     receipt.updated_at, receipt.message),
                )
                db.commit()
            except Exception:
                # 核对失败分支已自行 rollback 并写回执；其余异常确保事务结束。
                if db.in_transaction:
                    db.rollback()
                raise
            self._write_receipt_files(receipt)
            return receipt
        finally:
            db.close()

    def recover_on_startup(self) -> dict[str, Any]:
        """应用重开时调用：把进程异常退出时停在 copying 的运行标记为 paused。

        不自动续跑、不自动切换——运维/验收依据回执显式 resume/cutover，
        但状态与回执必须如实反映“上次复制停在哪里”。
        """
        db = self._autocommit_conn()
        try:
            ensure_schema(db)
            stale = db.execute(
                "SELECT run_id FROM migration_runs WHERE module=? AND phase='copying'",
                (MODULE,),
            ).fetchall()
            recovered = [row[0] for row in stale]
            for rid in recovered:
                db.execute(
                    "UPDATE migration_runs SET phase='paused', reason=COALESCE(reason,'interrupted_by_restart'), "
                    "updated_at=? WHERE run_id=?",
                    (now_iso(), rid),
                )
            state = self.get_state(db)
            if state and state["phase"] == PHASE_COPYING:
                db.execute(
                    "UPDATE migration_state SET phase='paused', updated_at=?, "
                    "detail='应用重启：上次复制未正常结束，已按回执保留检查点'",
                    (now_iso(),),
                )
            # autocommit 连接（isolation_level=None）下每条语句已立即落盘。
            return {"recovered_runs": recovered, "phase": (self.get_state(db) or {}).get("phase")}
        finally:
            db.close()


# --------------------------------------------------------------------------- CLI
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.migration",
        description="样本登记 JSON 台账 → sample_records 逐记录存储迁移工具",
    )
    parser.add_argument("--db", help="SQLite 数据库路径（默认取 WORKBENCH_DB 或 runtime/workbench.sqlite3）")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="查看迁移相位、计数与最新回执")

    p_run = sub.add_parser("run", help="开始复制；--stop-after N 可在 N 条后中止")
    p_run.add_argument("--stop-after", type=int, default=None)
    p_run.add_argument("--delay", type=float, default=0.0, help="每条复制间隔秒数（演练在线迟到写入用）")
    p_run.add_argument("--run-id", default=None)
    p_run.add_argument("--reason", default=None)

    p_resume = sub.add_parser("resume", help="凭回执/检查点续跑并补拷新登记")
    p_resume.add_argument("--run-id", default=None)
    p_resume.add_argument("--receipt", default=None, help="回执 JSON 文件路径")
    p_resume.add_argument("--stop-after", type=int, default=None)

    p_abort = sub.add_parser("abort", help="中止当前迁移并刷新回执")
    p_abort.add_argument("--run-id", default=None)

    p_rollback = sub.add_parser("rollback", help="回滚到旧 JSON 台账为正式存储")
    p_rollback.add_argument("--purge", action="store_true", help="同时清空 sample_records 副本")

    sub.add_parser("cutover", help="最终对账并原子切换到逐记录存储")

    p_receipt = sub.add_parser("receipt", help="打印最新回执 JSON")
    p_receipt.add_argument("--path", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    manager = MigrationManager(args.db) if getattr(args, "db", None) else MigrationManager()
    try:
        if args.command == "status":
            result = manager.status()
        elif args.command == "run":
            result = manager.start_run(
                stop_after=args.stop_after, delay=args.delay,
                run_id=args.run_id, reason=args.reason,
            ).to_dict()
        elif args.command == "resume":
            result = manager.resume(
                run_id=args.run_id, receipt_path=args.receipt,
                stop_after=args.stop_after,
            ).to_dict()
        elif args.command == "abort":
            result = manager.abort(run_id=args.run_id).to_dict()
        elif args.command == "rollback":
            result = manager.rollback(purge_target=args.purge).to_dict()
        elif args.command == "cutover":
            result = manager.cutover().to_dict()
        elif args.command == "receipt":
            result = manager.load_receipt(args.path)
        else:  # pragma: no cover
            parser.error(f"未知命令：{args.command}")
            return 2
    except MigrationError as exc:
        print(json.dumps({"ok": False, "message": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    output = {"ok": True, **result} if isinstance(result, dict) else {"ok": True, "result": result}
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
