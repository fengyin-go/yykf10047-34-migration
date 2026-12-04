"""SQLite 结构定义与种子写入（无全局单例，可被迁移 CLI 安全导入）。

``app.store.Store`` 与迁移引擎共用这里的 DDL；把它独立出来后，
``python -m app.migration`` 只导入本模块，不会在导入期实例化 Store、
也不会对 ``--db`` 指定的库做任何种子写入——迁移工具只面对真实台账。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS

#: 样本登记逐记录表：一条样本一行，id 即旧台账的原始数字身份。
SAMPLE_RECORD_DDL = """
CREATE TABLE IF NOT EXISTS sample_records (
    id INTEGER PRIMARY KEY,
    code TEXT,
    status TEXT,
    data TEXT NOT NULL,
    row_hash TEXT,
    run_id TEXT,
    copied_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

#: 迁移切换状态：每个被迁移模块一行。
MIGRATION_STATE_DDL = """
CREATE TABLE IF NOT EXISTS migration_state (
    module TEXT PRIMARY KEY,
    phase TEXT NOT NULL,
    run_id TEXT,
    receipt_path TEXT,
    started_at TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    detail TEXT
)
"""

#: 每次迁移运行的回执主表（含计数与完整回执 JSON）。
MIGRATION_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS migration_runs (
    run_id TEXT PRIMARY KEY,
    module TEXT NOT NULL,
    phase TEXT NOT NULL,
    stop_after INTEGER,
    source_count INTEGER NOT NULL DEFAULT 0,
    copied_count INTEGER NOT NULL DEFAULT 0,
    receipt_json TEXT NOT NULL,
    reason TEXT,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

#: 逐记录复制检查点：每个源记录一行，保证断点续跑与幂等。
MIGRATION_ITEMS_DDL = """
CREATE TABLE IF NOT EXISTS migration_items (
    run_id TEXT NOT NULL,
    module TEXT NOT NULL,
    record_id INTEGER NOT NULL,
    code TEXT,
    source_hash TEXT,
    target_hash TEXT,
    status TEXT NOT NULL,
    copied_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (run_id, module, record_id)
)
"""


def default_db_path() -> Path:
    """与历史行为一致：``WORKBENCH_DB`` 优先，否则用运行目录下 runtime/。"""
    return Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))


def ensure_schema(db: sqlite3.Connection) -> None:
    """创建旧台账、逐记录与迁移回执所需的全部表（幂等）。"""
    db.execute(
        "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
    )
    db.execute(SAMPLE_RECORD_DDL)
    db.execute(MIGRATION_STATE_DDL)
    db.execute(MIGRATION_RUNS_DDL)
    db.execute(MIGRATION_ITEMS_DDL)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_sample_records_code ON sample_records(code)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_migration_items_run ON migration_items(run_id, module)"
    )


def seed_modules(db: sqlite3.Connection) -> None:
    """只插入缺失的种子模块；已存在的模块（含验收造的真实台账）绝不覆盖。"""
    db.executemany(
        "INSERT OR IGNORE INTO modules VALUES (?,?)",
        [
            (name, json.dumps(rows, ensure_ascii=False))
            for name, rows in SEED_ROWS.items()
        ],
    )
