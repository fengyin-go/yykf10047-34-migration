"""Durable module records; a write transaction holds its snapshot through validation.

历史存储：``modules`` 表按模块存放整份 JSON 台账（18 个业务模块仍在使用）。

样本登记（``sample``）迁移后改为逐记录存储：每条样本一行放在
``sample_records`` 表，``id`` 沿用旧台账里的原始数字身份，``data`` 保存
该记录的完整原 JSON（原字段、状态、pending/abnormal 全部原样保留）。

迁移过程的回执与检查点放在 ``migration_state`` / ``migration_runs`` /
``migration_items`` 三张表里，与业务数据同一个 SQLite 文件，中止后重开
应用仍能依据回执续跑；在原子切换（cutover）完成之前，样本读写始终落在
旧 JSON 台账上，逐记录表只是副本，因此部分完成或回滚都不会被误读成空台账。

DDL 与种子写入放在 :mod:`app.db_schema`，以便迁移 CLI 不经过全局 Store
单例、不会在导入期给目标库补种子。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
from pathlib import Path

from app.db_schema import default_db_path, ensure_schema, seed_modules

__all__ = [
    "Store",
    "store",
    "default_db_path",
    "ensure_schema",
    "seed_modules",
]


class Store:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            ensure_schema(db)
            seed_modules(db)

    def bind(self, path: str | Path) -> None:
        """切换到另一个数据库文件（主要给隔离测试与演练脚本使用）。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            ensure_schema(db)
            seed_modules(db)

    def connect(self):
        import sqlite3

        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            try:
                yield
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
            finally:
                self.active.reset(token)

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        from app.seed import SEED_ROWS

        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, current, records = active
            return records if module == current else self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def sample_cutover_active(self, db=None) -> bool:
        """样本是否已原子切换到逐记录存储。"""
        if db is None:
            with closing(self.connect()) as conn:
                row = conn.execute(
                    "SELECT phase FROM migration_state WHERE module=?", ("sample",)
                ).fetchone()
        else:
            row = db.execute(
                "SELECT phase FROM migration_state WHERE module=?", ("sample",)
            ).fetchone()
        return bool(row and row[0] == "cutover")

    def overview(self):
        with closing(self.connect()) as db:
            cutover_sample = self.sample_cutover_active(db)
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                if key == "sample" and cutover_sample:
                    # 切换后以逐记录表为准统计，旧 JSON 只是切换前快照。
                    rows = [
                        json.loads(payload)
                        for (payload,) in db.execute(
                            "SELECT data FROM sample_records ORDER BY id"
                        )
                    ]
                else:
                    rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
