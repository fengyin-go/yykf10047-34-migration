# 实验记录协作台

实验室人员协同管理实验方案、试剂配制批次和观测记录，按项目归属核对实验结论。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 实验项目 | `project` | 实验项目 | 项目名称、立项日期、研究目标 |
| 实验方案 | `protocol` | 实验方案 | 方案编号、方案版本、适用范围 |
| 试剂配制 | `reagent` | 试剂配制 | 试剂名称、配制日期、批次编号 |
| 样本登记 | `sample` | 样本 | 样本编号、样本类型、采集日期 |
| 观测记录 | `observation` | 观测记录 | 观测时间、观测指标、测量数值 |
| 仪器校准 | `instrument` | 仪器校准 | 仪器名称、校准日期、校准结果 |
| 实验结论 | `conclusion` | 实验结论 | 结论编号、关联方案、结论摘要 |
| 偏差记录 | `deviation` | 偏差记录 | 偏差描述、发现时间、影响评估 |
| 温控日志 | `temperature` | 温控日志 | 记录时间、设定温度、实际温度 |
| 耗材领用 | `consumable` | 耗材领用 | 耗材名称、领用数量、领用日期 |
| 标本制作 | `specimen` | 标本制作 | 标本编号、来源样本、制作方法 |
| 培养监测 | `culture` | 培养监测 | 培养基批号、接种日期、生长状态 |
| 灭菌记录 | `sterilization` | 灭菌记录 | 灭菌方法、灭菌温度、持续时间 |
| 溶液标定 | `solution` | 溶液标定 | 溶液名称、标定日期、标定浓度 |
| 检测方法 | `method` | 检测方法 | 方法编号、方法来源、适用范围 |
| 方法验证 | `validation` | 方法验证 | 验证方法、验证参数、回收率值 |
| 废液处理 | `waste` | 废液处理 | 废液类型、产生日期、处理方式 |
| 安全巡检 | `safety` | 安全巡检 | 巡检日期、巡检区域、隐患描述 |
| 标准物质 | `reference` | 标准物质 | 物质名称、证书编号、定值日期 |
| 同行评审 | `review` | 同行评审 | 评审编号、评审意见、评审日期 |

## 样本登记迁移：JSON 台账 → 逐记录存储（S11）

样本登记（`sample`）原来和其他模块一样，把整份记录数组以 JSON 存在 SQLite
`modules` 表的 `records` 列里。现已迁移为**逐记录存储**：每条样本一行放在
`sample_records` 表，主键 `id` 就是旧台账里的原始数字身份，`data` 列保存该
记录的完整原 JSON（中文字段、`status`、`pending`、`abnormal` 全部原样保留）。

迁移期间应用不停机：切换（cutover）完成前，样本的读写始终落在旧 JSON 台账，
`sample_records` 只是带回执检查点的副本；复制中途新来的登记继续写旧台账，
续跑/切换前的最终对账会按原 `id` 幂等补拷，因此迟到记录不会漏、也不会被
回放成两条。原子切换在一个 `BEGIN IMMEDIATE` 事务里完成“最终补拷 → 逐行
核对 → 相位翻转”，核对失败绝不切换。部分完成、中止或回滚后读取仍走旧台账，
不会把残缺副本或空表解释成空台账；种子数据只 `INSERT OR IGNORE`，从不覆盖
已有台账行。

### 存储与回执

同一数据库文件内新增：

| 表 | 作用 |
| --- | --- |
| `sample_records` | 样本逐记录表（`id` 主键、`code` 展示编号、`data` 完整原 JSON、`row_hash`、`run_id`） |
| `migration_state` | 迁移相位：`not_started / copying / paused / copied / cutover / rolled_back` |
| `migration_runs` | 每次运行的回执主表（计数、完整回执 JSON、中止原因） |
| `migration_items` | 每条源记录的复制检查点（源/目标哈希、状态），支持断点续跑与幂等 |

回执同时落盘到 `<数据库所在目录>/migrations/sample-receipt.json`（最新）与
`sample-receipt-<run_id>.json`（每轮一份）。应用启动时只做回执恢复
（把异常中断停在 `copying` 的运行标记为 `paused`），**不会**自动迁移或切换。

### 命令行（在 `backend/` 目录下）

```bash
# 查看相位、计数与最新回执
.venv/bin/python -m app.migration --db runtime/workbench.sqlite3 status
# 或：.venv/bin/python migrate_sample.py status

# 在线复制；--stop-after N 复制 N 条后干净中止（演练“复制一半”）
.venv/bin/python -m app.migration run --stop-after 2

# 中止后凭回执续跑（会重新扫描旧台账，补入复制途中的新登记）
.venv/bin/python -m app.migration resume --receipt runtime/migrations/sample-receipt.json

# 最终对账并原子切换到逐记录存储
.venv/bin/python -m app.migration cutover

# 回滚到旧 JSON 台账为正式存储（默认保留逐记录副本备查；--purge 清空副本）
.venv/bin/python -m app.migration rollback
```

`--db` 可省略，此时取环境变量 `WORKBENCH_DB`，再否则为
`runtime/workbench.sqlite3`（与后端默认库一致）。

### HTTP 运维接口（后端启动后）

- `GET  /api/health`（额外返回 `sample_migration_phase`）
- `GET  /api/admin/migrations/sample/status`
- `GET  /api/admin/migrations/sample/receipt`
- `POST /api/admin/migrations/sample/run`，body：`{"stop_after": 2}`
- `POST /api/admin/migrations/sample/resume`，body：`{"receipt": "<回执路径>"}`
- `POST /api/admin/migrations/sample/abort`
- `POST /api/admin/migrations/sample/rollback`，body：`{"purge_target": false}`
- `POST /api/admin/migrations/sample/cutover`

### 标本来源清单与数字身份引用

- `GET /api/specimen/sources`（等价 `GET /api/sample/sources`）返回标本制作
  可选的来源清单：每条样本带数字 `id`、展示编号 `样本编号` 和消歧标签；同一
  展示编号对应多条不同来源时，每条都标 `duplicate_code`。
- 登记标本时提交 `来源样本ID`（数字身份，权威）；服务端解析后把样本实际的
  `样本编号` 回写到标本的 `来源样本`，并保存 `来源身份核验` 标记。只传同名
  展示编号且命中多条时返回 `ok:false` 与 `candidates`（候选数字 ID），必须
  按 ID 选择；不存在的 ID 直接拒绝。
- 双向回查：
  - 标本侧：`GET /api/specimen/{标本id}/source` → 实际来源样本与
    `identity_verified / code_matches`；
  - 样本侧：`GET /api/sample/{样本id}/specimens` → 所有以数字 ID 引用它的标本。
- 前端「标本制作」页顶部有“标本来源清单”面板，点击任一条目即打开登记弹窗并
  预选该数字身份；登记弹窗的来源字段同时保留文本输入与按 ID 的下拉选择，
  同名歧义时直接列出候选按钮；标本行有“核验来源”，样本行有“标本引用”。

### 验收与自测

```bash
cd backend
.venv/bin/python -m pytest tests/ -q          # 含 tests/test_sample_migration.py 的 14 项迁移验收（全套 22 项）
.venv/bin/python scripts/acceptance_check.py  # 黑盒全链路：真实 uvicorn + CLI + HTTP，39 项检查
```

`scripts/acceptance_check.py` 会在临时目录构造“三状态样本 + 同名记录”旧库，
演练半途中止→重启凭回执恢复→迟到第 5 笔→续跑切换→重启对照→标本按 ID 引用
双向核验→回滚不丢台账→无来源库被拒的完整剧本。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
- 样本模块的存储路由在 `app/sample_store.py`（按迁移相位在旧 JSON 台账与
  `sample_records` 逐记录表之间切换），迁移引擎与 CLI 在 `app/migration.py`，
  表结构与种子在 `app/db_schema.py`。
