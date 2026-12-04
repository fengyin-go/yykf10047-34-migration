#!/usr/bin/env python3
"""样本登记迁移入口（薄封装）：等价于 ``python -m app.migration``。

常用命令（在 backend/ 目录下）::

    .venv/bin/python migrate_sample.py status
    .venv/bin/python migrate_sample.py run --stop-after 2   # 复制两条后中止（演练）
    .venv/bin/python migrate_sample.py resume              # 凭回执续跑
    .venv/bin/python migrate_sample.py cutover             # 对账并原子切换
    .venv/bin/python migrate_sample.py rollback             # 回退到旧 JSON 台账

数据库路径用 ``--db`` 或环境变量 ``WORKBENCH_DB`` 指定，默认
``runtime/workbench.sqlite3``。
"""
from __future__ import annotations

import sys

from app.migration import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
