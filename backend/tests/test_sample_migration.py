"""S11 样本登记 JSON 台账 → 逐记录存储迁移的验收测试。

覆盖任务描述的全部关键条款：
1. 迁移前保留三个不同状态样本 + 一条同名编号记录，切换后编号/字段/值逐一对照；
2. 复制中途新增样本，切换后该行只有一条（不丢、不回放成两条）；
3. 中止迁移并凭回执重开应用，原资料可读，不用种子数据冒充；
4. 部分完成/回滚/缺来源时不把台账解释成空；
5. 标本制作按数字身份引用来源，样本与标本两边都能回查并核验身份；
6. 同名展示编号的歧义必须按数字 id 消歧。
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.errors import BusinessError
from app.migration import (
    MigrationError,
    MigrationManager,
    main as migration_cli_main,
)
from app.schemas import EntryPayload
from app.seed import SEED_ROWS
from app.services import SERVICES
from app.store import store
from app.routers.migration import migration_receipt, migration_status
from app.routers.resource import create_entry as api_create_entry
from app.routers.sources import list_sample_sources, sample_specimens, specimen_source

DUP_CODE = "SAMP-DUP-01"
LATE_CODE = "SAMP-LATE-05"

# 迁移前的真实旧台账：三个状态各一条 + 一条与 id=1 同展示编号的不同来源记录。
SCENARIO_SAMPLE_ROWS = [
    {
        "id": 1, "status": "草稿", "pending": True, "abnormal": False,
        "样本编号": DUP_CODE, "样本类型": "石蜡切片-来源甲", "采集日期": "2026-11-01",
        "保存条件": "4℃冷藏", "负责人": "张三",
        "附注": "同名展示编号·来源甲（旧库两条不同来源样本之一）",
    },
    {
        "id": 2, "status": "待确认", "pending": True, "abnormal": True,
        "样本编号": "SAMP-STATUS-02", "样本类型": "冷冻组织", "采集日期": "2026-11-02",
        "保存条件": "-80℃", "负责人": "李四", "附注": "三个不同状态之一：待确认",
    },
    {
        "id": 3, "status": "已确认", "pending": False, "abnormal": False,
        "样本编号": "SAMP-STATUS-03", "样本类型": "血液样本", "采集日期": "2026-11-03",
        "保存条件": "常温", "负责人": "王五", "附注": "三个不同状态之一：已确认",
    },
    {
        "id": 4, "status": "草稿", "pending": True, "abnormal": False,
        "样本编号": DUP_CODE, "样本类型": "石蜡切片-来源乙", "采集日期": "2026-11-04",
        "保存条件": "室温干燥", "负责人": "赵六",
        "附注": "同名记录：与 id=1 共用展示编号但来源不同，数字身份 id=4",
    },
]

LATE_ROW_VALUES = {
    "样本编号": LATE_CODE,
    "样本类型": "迟到登记-第三笔",
    "采集日期": "2026-11-05",
    "保存条件": "冷链",
    "负责人": "钱七",
    "附注": "复制到一半才接受的新登记，标本经办人正要选它作为来源",
}


def build_legacy_db(path: Path, *, sample_rows=None) -> Path:
    """构造旧版数据库：modules 表按模块存 JSON；样本换成验收场景数据。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    for name, rows in SEED_ROWS.items():
        con.execute(
            "INSERT INTO modules VALUES (?,?)",
            (name, json.dumps(rows, ensure_ascii=False)),
        )
    con.execute(
        "UPDATE modules SET records=? WHERE name='sample'",
        (json.dumps(sample_rows if sample_rows is not None else SCENARIO_SAMPLE_ROWS,
                     ensure_ascii=False),),
    )
    con.commit()
    con.close()
    return path


@pytest.fixture
def bound_db(tmp_path):
    """把全局 Store/网关/服务绑定到本次用例的临时旧库，结束后还原。"""
    db = build_legacy_db(tmp_path / "scenario.sqlite3")
    original_path = store.path
    store.bind(db)
    try:
        yield db
    finally:
        store.bind(original_path)


def raw_sample_rows(db: Path) -> dict[int, dict]:
    con = sqlite3.connect(db)
    try:
        return {
            int(rid): json.loads(payload)
            for rid, payload in con.execute("SELECT id, data FROM sample_records")
        }
    finally:
        con.close()


def raw_legacy_sample(db: Path) -> list[dict]:
    con = sqlite3.connect(db)
    try:
        encoded = con.execute(
            "SELECT records FROM modules WHERE name='sample'"
        ).fetchone()[0]
        return json.loads(encoded)
    finally:
        con.close()


class TestMigrationAcceptance:
    def test_fixture_has_three_statuses_and_duplicate_code(self, bound_db):
        sample = SERVICES["sample"]
        rows, total = sample.list_entries(page=1, size=200)
        assert total == 4
        by_id = {r["id"]: r for r in rows}
        assert {by_id[1]["status"], by_id[2]["status"], by_id[3]["status"]} == {
            "草稿", "待确认", "已确认"
        }
        dup = [r for r in rows if r["样本编号"] == DUP_CODE]
        assert [r["id"] for r in dup] == [1, 4]
        assert dup[0]["样本类型"] != dup[1]["样本类型"]
        # 真实验收数据在场，种子样例没有冒充。
        assert all("样本登记样例" not in str(r.get("样本类型", "")) for r in rows)

    def test_full_migration_compares_every_field_after_cutover(self, bound_db):
        manager = MigrationManager(bound_db)
        receipt = manager.start_run()
        assert receipt.phase == "copied" and receipt.source_count == 4
        final = manager.cutover()
        assert final.phase == "cutover" and final.verify["ok"]

        sample = SERVICES["sample"]
        rows, total = sample.list_entries(page=1, size=200)
        assert total == 4
        migrated = {r["id"]: r for r in rows}
        original = {r["id"]: r for r in SCENARIO_SAMPLE_ROWS}
        # 编号、字段、值、状态逐项对照（含 pending/abnormal 标记）。
        for rid, expected in original.items():
            assert migrated[rid] == expected, f"id={rid} 迁移后字段/值不一致"

        raw = raw_sample_rows(bound_db)
        assert sorted(raw) == [1, 2, 3, 4]
        for rid, expected in original.items():
            assert raw[rid] == expected

        state = sqlite3.connect(bound_db).execute(
            "SELECT phase FROM migration_state WHERE module='sample'"
        ).fetchone()[0]
        assert state == "cutover"
        assert Path(bound_db.parent / "migrations" / "sample-receipt.json").exists()

    def test_abort_and_restart_uses_receipt_and_keeps_original_data(self, bound_db):
        manager = MigrationManager(bound_db)
        partial = manager.start_run(stop_after=2)
        assert partial.phase == "paused" and partial.copied_count == 2
        receipt_file = bound_db.parent / "migrations" / "sample-receipt.json"
        assert receipt_file.exists()

        # 模拟应用进程重开：新管理器做启动恢复，全局服务（同一绑定库）继续服务。
        restarted = MigrationManager(bound_db)
        recovery = restarted.recover_on_startup()
        assert recovery["phase"] == "paused"
        status = restarted.status()
        assert status["phase"] == "paused"
        assert status["latest_run"]["run_id"] == partial.run_id

        sample = SERVICES["sample"]
        rows, total = sample.list_entries(page=1, size=200)
        # 部分复制期间读的是旧 JSON 台账：4 条原资料全部可读。
        assert total == 4
        by_id = {r["id"]: r for r in rows}
        assert by_id[4]["附注"].startswith("同名记录")
        assert by_id[1]["负责人"] == "张三"
        assert all("样本登记样例" not in json.dumps(r, ensure_ascii=False) for r in rows)
        # 逐记录表只有 2 行副本，但绝不影响读取结果。
        assert raw_sample_rows(bound_db).keys() == {1, 2}

        # 依据回执文件续跑并切换。
        resumed = restarted.resume(receipt_path=receipt_file)
        assert resumed.phase == "copied" and resumed.source_count == 4
        cut = restarted.cutover()
        assert cut.phase == "cutover"
        rows_after, total_after = sample.list_entries(page=1, size=200)
        assert total_after == 4
        assert {r["id"] for r in rows_after} == {1, 2, 3, 4}

    def test_late_registration_halfway_copied_exactly_once(self, bound_db):
        manager = MigrationManager(bound_db)
        manager.start_run(stop_after=2)  # 先复制 id=1,2

        # 复制途中，登记台接受了迟到的第五笔（走仍在线的旧台账写入路径）。
        sample = SERVICES["sample"]
        late, missing = sample.create_entry(LATE_ROW_VALUES)
        assert missing == [] and late["id"] == 5
        rows_before, total_before = sample.list_entries(page=1, size=200)
        assert total_before == 5 and [r["id"] for r in rows_before] == [1, 2, 3, 4, 5]

        receipt = manager.resume()  # 重新扫描旧台账，补拷 id=3,4,5 并幂等重拷
        assert receipt.source_count == 5
        assert receipt.verify["ok"] and receipt.verify["missing_ids"] == []
        manager.cutover()

        con = sqlite3.connect(bound_db)
        try:
            table_count = con.execute("SELECT COUNT(*) FROM sample_records").fetchone()[0]
            distinct_ids = con.execute("SELECT COUNT(DISTINCT id) FROM sample_records").fetchone()[0]
            ids = [r[0] for r in con.execute("SELECT id FROM sample_records ORDER BY id")]
            item_rows = con.execute(
                "SELECT record_id, COUNT(*) FROM migration_items GROUP BY run_id, record_id"
            ).fetchall()
        finally:
            con.close()
        # 切换后该行仍只有一条：总量、主键、检查点都不允许重复回放。
        assert table_count == 5 == distinct_ids
        assert ids == [1, 2, 3, 4, 5]
        assert all(count == 1 for _, count in item_rows)

        migrated = {r["id"]: r for r in sample.list_entries(page=1, size=200)[0]}
        assert migrated[5]["样本编号"] == LATE_CODE
        assert migrated[5]["负责人"] == "钱七"
        assert migrated[5]["status"] == "草稿"
        # 旧台账里的迟到行与逐记录表里的副本完全一致。
        assert raw_sample_rows(bound_db)[5] == raw_legacy_sample(bound_db)[-1]

        # 切换后新登记直接进逐记录表，id 接续且不产生重复。
        new_entry, _ = sample.create_entry({
            "样本编号": "SAMP-AFTER", "样本类型": "切换后", "采集日期": "2026-12-04",
        })
        assert new_entry["id"] == 6
        assert raw_sample_rows(bound_db).keys() == {1, 2, 3, 4, 5, 6}

    def test_rollback_and_partial_target_never_read_as_empty(self, bound_db):
        manager = MigrationManager(bound_db)
        manager.start_run()  # 完整复制但未切换
        assert len(raw_sample_rows(bound_db)) == 4

        rolled = manager.rollback()
        assert rolled.phase == "rolled_back"
        sample = SERVICES["sample"]
        rows, total = sample.list_entries(page=1, size=200)
        assert total == 4 and {r["id"] for r in rows} == {1, 2, 3, 4}

        # 即使逐记录表被清空（模拟部分完成/回滚后的残缺副本），旧台账仍是真相。
        con = sqlite3.connect(bound_db)
        con.execute("DELETE FROM sample_records")
        con.commit()
        con.close()
        rows, total = sample.list_entries(page=1, size=200)
        assert total == 4 and rows[0]["样本编号"] == DUP_CODE

        # purge 回滚路径同样不影响旧台账可读。
        manager.rollback(purge_target=True)
        assert raw_legacy_sample(bound_db) == SCENARIO_SAMPLE_ROWS

    def test_missing_legacy_ledger_is_refused_not_seeded(self, tmp_path):
        db = tmp_path / "no-sample-ledger.sqlite3"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        con.execute("INSERT INTO modules VALUES ('project', '[]')")
        con.commit()
        con.close()
        manager = MigrationManager(db)
        with pytest.raises(MigrationError, match="缺少 sample"):
            manager.start_run()
        with pytest.raises(MigrationError, match="缺少 sample"):
            manager.cutover()
        # 拒绝迁移后不得留下运行/切换状态，逐记录表也必须为空（不能把空表当台账）。
        con = sqlite3.connect(db)
        try:
            assert con.execute("SELECT COUNT(*) FROM sample_records").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM migration_runs").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM migration_state").fetchone()[0] == 0
        finally:
            con.close()

    def test_hard_crash_mid_copy_recovers_from_checkpoint(self, bound_db):
        manager = MigrationManager(bound_db)
        partial = manager.start_run(stop_after=2)
        # 模拟进程在复制中途被 kill -9：运行/状态停留在 copying（回执停在最后一条）。
        con = sqlite3.connect(bound_db)
        con.execute("UPDATE migration_runs SET phase='copying' WHERE run_id=?", (partial.run_id,))
        con.execute("UPDATE migration_state SET phase='copying' WHERE module='sample'")
        con.commit()
        con.close()

        # 应用重开：启动恢复把僵死的 copying 标记为 paused，检查点不丢。
        restarted = MigrationManager(bound_db)
        recovery = restarted.recover_on_startup()
        assert partial.run_id in recovery["recovered_runs"]
        assert restarted.status()["phase"] == "paused"
        assert raw_sample_rows(bound_db).keys() == {1, 2}

        # 凭最新回执续跑（不指定 run）并切换，5... 这里仍是 4 条原始数据，全部一致。
        resumed = restarted.resume()
        assert resumed.phase == "copied" and resumed.verify["ok"]
        restarted.cutover()
        rows, total = SERVICES["sample"].list_entries(page=1, size=200)
        assert total == 4 and {r["id"] for r in rows} == {1, 2, 3, 4}
        assert len(raw_sample_rows(bound_db)) == 4

    def test_cli_smoke(self, bound_db, capsys):
        rc = migration_cli_main(["--db", str(bound_db), "run", "--stop-after", "1"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True and out["phase"] == "paused"
        rc = migration_cli_main(["--db", str(bound_db), "status"])
        assert rc == 0
        status = json.loads(capsys.readouterr().out)
        assert status["phase"] == "paused"

    def test_admin_router_endpoints_drive_full_flow(self, bound_db):
        from app.routers.migration import (
            ResumePayload,
            RunPayload,
            migration_cutover,
            migration_resume,
            migration_run,
        )

        run_resp = migration_run(RunPayload(stop_after=2))
        assert run_resp["ok"] is True
        assert run_resp["receipt"]["phase"] == "paused"
        assert migration_status()["phase"] == "paused"

        resume_resp = migration_resume(ResumePayload())
        assert resume_resp["ok"] is True
        assert resume_resp["receipt"]["phase"] == "copied"

        cut_resp = migration_cutover()
        assert cut_resp["ok"] is True
        assert cut_resp["receipt"]["phase"] == "cutover"

        # 重复切换是可预期的业务错误信封，而不是 500。
        again = migration_cutover()
        assert again["ok"] is False and "cutover" in again["message"]


class TestSpecimenReference:
    def test_specimen_links_numeric_identity_both_sides(self, bound_db):
        manager = MigrationManager(bound_db)
        manager.start_run()
        manager.cutover()  # 切换后走逐记录存储

        sample = SERVICES["sample"]
        specimen = SERVICES["specimen"]

        options = specimen.source_options()
        assert len(options) == 4
        option_ids = [o["id"] for o in options]
        assert set(option_ids) == {1, 2, 3, 4}
        dup_options = [o for o in options if o["样本编号"] == DUP_CODE]
        assert {o["id"] for o in dup_options} == {1, 4}
        assert all("数字ID" in o["display_label"] for o in dup_options)

        # 经办人选了同名编号之外、迁移迟到场景对应的具体数字身份（这里用 id=4 同名乙）。
        entry, missing = specimen.create_entry({
            "标本编号": "SPEC-ACC-001",
            "来源样本": DUP_CODE,
            "来源样本ID": 4,
            "制作方法": "石蜡包埋切片",
            "保存位置": "标本柜A-01",
            "负责人": "标本经办人",
            "附注": "按数字身份选择同名编号的来源乙",
        })
        assert missing == [] and entry is not None
        assert entry["来源样本ID"] == 4
        assert entry["来源样本"] == DUP_CODE
        assert entry["来源身份核验"] == "已按数字ID核验"
        spec_id = entry["id"]

        # 标本侧回查 + 身份校验。
        source_view = specimen.source_of(spec_id)
        assert source_view["identity_verified"] is True
        assert source_view["code_matches"] is True
        assert source_view["source_sample_id"] == 4
        assert source_view["source"]["id"] == 4
        assert source_view["source"]["样本类型"] == "石蜡切片-来源乙"

        # 样本侧回查引用它的标本。
        linked = specimen.specimens_for_sample(4)
        assert [s["id"] for s in linked] == [spec_id]
        assert sample.get_entry(4)["附注"].startswith("同名记录")

    def test_duplicate_code_text_only_is_ambiguous(self, bound_db):
        MigrationManager(bound_db).start_run()
        specimen = SERVICES["specimen"]
        with pytest.raises(BusinessError) as excinfo:
            specimen.create_entry({
                "标本编号": "SPEC-AMB-1",
                "来源样本": DUP_CODE,  # 只给展示编号，两条来源无法唯一确定
                "制作方法": "冰冻",
            })
        assert excinfo.value.candidates is not None
        assert {c["id"] for c in excinfo.value.candidates} == {1, 4}

    def test_unknown_numeric_id_rejected(self, bound_db):
        specimen = SERVICES["specimen"]
        with pytest.raises(BusinessError, match="999"):
            specimen.create_entry({
                "标本编号": "SPEC-BAD-1",
                "来源样本": "不存在",
                "来源样本ID": 999,
                "制作方法": "石蜡",
            })

    def test_unique_code_text_auto_links_and_legacy_free_text_kept(self, bound_db):
        specimen = SERVICES["specimen"]
        entry, missing = specimen.create_entry({
            "标本编号": "SPEC-UNIQ-1",
            "来源样本": "SAMP-STATUS-03",
            "制作方法": "染色",
        })
        assert missing == []
        assert entry["来源样本ID"] == 3
        view = specimen.source_of(entry["id"])
        assert view["identity_verified"] is True and view["source"]["status"] == "已确认"

        # 种子里的旧标本只有自由文本来源、没有数字 ID：仍可办理动作，不被迁移打断。
        seed_specimen = specimen.get_entry(1)
        assert seed_specimen is not None and "来源样本ID" not in seed_specimen
        view = specimen.source_of(1)
        assert view["identity_verified"] is False and view["source"] is None
        updated, msg = specimen.run_action(1, "撤回记录")
        assert updated is not None and updated["abnormal"] is True

    def test_router_layer_full_link_flow(self, bound_db):
        manager = MigrationManager(bound_db)
        manager.start_run()
        manager.cutover()
        # 再补一笔迟到样本，模拟验收叙事里“正要选第三笔”。
        late, _ = SERVICES["sample"].create_entry(LATE_ROW_VALUES)
        assert late["id"] == 5

        # 健康检查回报迁移相位。
        from app.main import health

        assert health()["ok"] is True
        assert health()["sample_migration_phase"] == "cutover"

        # 标本来源清单（HTTP 路由函数层；真实 ASGI 路由由 scripts 验收脚本覆盖）。
        sources = list_sample_sources()
        assert sources["total"] == 5
        ids = {item["id"] for item in sources["items"]}
        assert ids == {1, 2, 3, 4, 5}
        assert any(item["duplicate_code"] for item in sources["items"])

        # 同名编号仅传文本 → 业务失败并带候选（路由层把 BusinessError 转成 ok=False）。
        amb = api_create_entry("specimen", EntryPayload(values={
            "标本编号": "SPEC-HTTP-AMB", "来源样本": DUP_CODE, "制作方法": "石蜡",
        }))
        assert amb.ok is False
        assert {c["id"] for c in amb.candidates} == {1, 4}

        # 按数字身份选择迟到的第五笔。
        created = api_create_entry("specimen", EntryPayload(values={
            "标本编号": "SPEC-HTTP-OK",
            "来源样本": LATE_CODE,
            "来源样本ID": 5,
            "制作方法": "超薄切片",
            "负责人": "标本经办人",
        }))
        assert created.ok is True, created.message
        spec_id = created.entry["id"]
        assert created.entry["来源样本ID"] == 5

        source_view = specimen_source(spec_id)
        assert source_view["identity_verified"] is True
        assert source_view["source_sample_id"] == 5
        assert source_view["source"]["样本编号"] == LATE_CODE

        refs = sample_specimens(5)
        assert refs["total"] == 1 and refs["items"][0]["id"] == spec_id

        sample_detail = SERVICES["sample"].get_entry(5)
        assert sample_detail["id"] == 5 and sample_detail["负责人"] == "钱七"

        # 迁移管理接口可查回执与相位。
        status = migration_status()
        assert status["phase"] == "cutover"
        receipt = migration_receipt()
        assert receipt["receipt"]["phase"] == "cutover"

        # 通用列表的筛选语义在逐记录网关上保持一致。
        confirmed, total = SERVICES["sample"].list_entries(status="已确认", page=1, size=200)
        assert total == 1 and [r["id"] for r in confirmed] == [3]
