#!/usr/bin/env python3
"""S11 验收场景的黑盒演练：真实 uvicorn + 迁移 CLI + HTTP 接口全链路。

用法（在 backend/ 目录下）::

    .venv/bin/python scripts/acceptance_check.py

脚本会在临时目录构造“旧库”（modules 按模块 JSON 台账，sample 含三个不同
状态样本 + 一条同名编号记录），然后：

1. 启动后端，确认切换前旧台账 4 条可读、种子不冒充；
2. CLI 复制 2 条后中止，生成回执；重启应用（依据回执恢复）；
3. 重启期间经 HTTP 新增迟到的第 5 笔样本；
4. 凭回执 resume + cutover，重启后逐记录数据与原值逐条一致、无重复；
5. 标本来源清单按数字 ID 展示同名两条；歧义文本被拒并返回候选；
6. 登记标本引用迟到的第 5 笔，标本侧与样本侧双向回查并核验数字身份；
7. 回滚后 HTTP 仍读到完整旧台账（不被解释成空台账），再切换恢复；
8. 无 sample 台账行的库被迁移工具拒绝。

全部检查通过时退出码 0，否则非 0。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

DUP_CODE = "SAMP-DUP-01"
LATE_CODE = "SAMP-LATE-05"

SCENARIO_ROWS = [
    {"id": 1, "status": "草稿", "pending": True, "abnormal": False,
     "样本编号": DUP_CODE, "样本类型": "石蜡切片-来源甲", "采集日期": "2026-11-01",
     "保存条件": "4℃冷藏", "负责人": "张三",
     "附注": "同名展示编号·来源甲（旧库两条不同来源样本之一）"},
    {"id": 2, "status": "待确认", "pending": True, "abnormal": True,
     "样本编号": "SAMP-STATUS-02", "样本类型": "冷冻组织", "采集日期": "2026-11-02",
     "保存条件": "-80℃", "负责人": "李四", "附注": "三个不同状态之一：待确认"},
    {"id": 3, "status": "已确认", "pending": False, "abnormal": False,
     "样本编号": "SAMP-STATUS-03", "样本类型": "血液样本", "采集日期": "2026-11-03",
     "保存条件": "常温", "负责人": "王五", "附注": "三个不同状态之一：已确认"},
    {"id": 4, "status": "草稿", "pending": True, "abnormal": False,
     "样本编号": DUP_CODE, "样本类型": "石蜡切片-来源乙", "采集日期": "2026-11-04",
     "保存条件": "室温干燥", "负责人": "赵六",
     "附注": "同名记录：与 id=1 共用展示编号但来源不同，数字身份 id=4"},
]

LATE_VALUES = {
    "样本编号": LATE_CODE,
    "样本类型": "迟到登记-第三笔",
    "采集日期": "2026-11-05",
    "保存条件": "冷链",
    "负责人": "钱七",
    "附注": "复制到一半才接受的新登记，标本经办人正要选它作为本次来源",
}

checks: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    checks.append((name, bool(condition), detail))
    print(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail and not condition else ""))


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def build_fixture(db: Path, rows: list[dict]) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    con.execute(
        "INSERT INTO modules (name, records) VALUES ('sample', ?)",
        (json.dumps(rows, ensure_ascii=False),),
    )
    con.commit()
    con.close()


def http_request(port: int, method: str, path: str, body: dict | None = None):
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def wait_health(port: int, proc: subprocess.Popen, log_path: Path, timeout: float = 30.0):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"后端进程提前退出：\n{tail}")
        try:
            status, payload = http_request(port, "GET", "/api/health")
            if status == 200 and payload.get("ok"):
                return payload
        except Exception as exc:  # noqa: BLE001 - 启动中连接拒绝属正常
            last = str(exc)
        time.sleep(0.4)
    raise RuntimeError(f"后端健康检查超时：{last}\n{log_path.read_text(errors='replace')[-2000:]}")


def start_server(db: Path, port: int, workdir: Path):
    env = os.environ.copy()
    env["WORKBENCH_DB"] = str(db)
    log_path = workdir / f"uvicorn-{port}.log"
    log = log_path.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(BACKEND_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    health = wait_health(port, proc, log_path)
    return proc, log, log_path, health


def stop_server(proc: subprocess.Popen, log) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
    log.close()


def cli(db: Path, *args: str, expect_ok: bool = True, use_env_db: bool = True) -> dict:
    env = os.environ.copy()
    if use_env_db:
        env["WORKBENCH_DB"] = str(db)
    else:
        env.pop("WORKBENCH_DB", None)
    proc = subprocess.run(
        [sys.executable, "-m", "app.migration", "--db", str(db), *args],
        cwd=str(BACKEND_DIR), env=env, capture_output=True, text=True, timeout=90,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        payload = {"_stdout": proc.stdout, "_stderr": proc.stderr}
    if expect_ok and proc.returncode != 0:
        raise AssertionError(f"CLI {args} 失败 rc={proc.returncode}\n{proc.stdout}\n{proc.stderr}")
    return payload


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="s11-acceptance-"))
    print(f"演练工作目录：{workdir}")
    db = workdir / "workbench.sqlite3"
    build_fixture(db, SCENARIO_ROWS)
    port = free_port()

    server = None
    log = None
    try:
        # ---- 1. 首次启动：切换前旧台账可读，种子不冒充 --------------------
        server, log, log_path, health = start_server(db, port, workdir)
        check("健康检查就绪", health.get("ok") is True)
        check("启动时迁移相位为 not_started", health.get("sample_migration_phase") == "not_started",
              str(health.get("sample_migration_phase")))
        status, payload = http_request(port, "GET", "/api/sample?size=200")
        check("切换前列表 200", status == 200)
        before = {row["id"]: row for row in payload["items"]}
        check("切换前读到 4 条真实样本", payload["total"] == 4 and set(before) == {1, 2, 3, 4},
              f"total={payload.get('total')} ids={sorted(before)}")
        check("三个状态不同", {before[1]["status"], before[2]["status"], before[3]["status"]} ==
              {"草稿", "待确认", "已确认"})
        check("同名编号两条都在且字段不同",
              [r["id"] for r in payload["items"] if r["样本编号"] == DUP_CODE] == [1, 4]
              and before[1]["样本类型"] != before[4]["样本类型"])
        check("种子样例没有冒充真实台账",
              all("样本登记样例" not in json.dumps(r, ensure_ascii=False) for r in payload["items"]))

        # ---- 2. 复制一半中止，生成回执 -----------------------------------
        partial = cli(db, "run", "--stop-after", "2")
        receipt = partial.get("receipt", partial)
        check("CLI 复制 2 条后暂停", partial.get("ok") is True and receipt["phase"] == "paused"
              and receipt["copied_count"] == 2, json.dumps(receipt, ensure_ascii=False)[:300])
        # 回执写在数据库同级的 migrations/ 目录（db 位于本次临时工作目录）。
        receipt_file = db.parent / "migrations" / "sample-receipt.json"
        check("回执文件落盘", receipt_file.exists())
        status, admin = http_request(port, "GET", "/api/admin/migrations/sample/status")
        check("管理接口回报 paused", status == 200 and admin.get("phase") == "paused")

        # ---- 3. 中止后重开应用（新进程），凭回执恢复且原资料可读 ----------
        stop_server(server, log)
        server = log = None
        server, log, log_path, health = start_server(db, port, workdir)
        check("重开后健康检查相位 paused", health.get("sample_migration_phase") == "paused",
              str(health.get("sample_migration_phase")))
        _, receipt_view = http_request(port, "GET", "/api/admin/migrations/sample/receipt")
        check("重开后可读取同一回执 run",
              receipt_view.get("receipt", {}).get("run_id") == receipt["run_id"])
        _, payload = http_request(port, "GET", "/api/sample?size=200")
        reopened = {row["id"]: row for row in payload["items"]}
        check("重开后原 4 条资料仍可读", payload["total"] == 4 and set(reopened) == {1, 2, 3, 4})
        check("重开后原值未被种子替换",
              reopened[4]["负责人"] == "赵六" and reopened[1]["附注"].startswith("同名展示编号"))

        # ---- 4. 复制途中迟到的第三/第五笔登记被应用接受 --------------------
        status, created = http_request(port, "POST", "/api/sample", {"values": LATE_VALUES})
        check("迟到新登记 HTTP 接受", status == 200 and created.get("ok") is True
              and created["entry"]["id"] == 5, json.dumps(created, ensure_ascii=False)[:300])
        _, payload = http_request(port, "GET", "/api/sample?size=200")
        check("暂停相位下新登记进入旧台账且立即可查", payload["total"] == 5
              and [r["id"] for r in payload["items"]] == [1, 2, 3, 4, 5])

        # ---- 5. 凭回执续跑 + 原子切换 -------------------------------------
        resumed = cli(db, "resume", "--receipt", str(receipt_file))
        rreceipt = resumed.get("receipt", resumed)
        check("续跑对账 5 条全部一致", rreceipt["phase"] == "copied"
              and rreceipt["source_count"] == 5 and rreceipt["verify"]["ok"],
              json.dumps(rreceipt.get("verify"), ensure_ascii=False)[:300])
        cut = cli(db, "cutover")
        creceipt = cut.get("receipt", cut)
        check("cutover 原子切换完成", cut.get("ok") is True and creceipt["phase"] == "cutover"
              and creceipt["copied_count"] == 5)

        # ---- 6. 切换后再次重开，逐记录数据逐条对照 ------------------------
        stop_server(server, log)
        server = log = None
        server, log, log_path, health = start_server(db, port, workdir)
        check("切换后重开相位 cutover", health.get("sample_migration_phase") == "cutover")
        _, payload = http_request(port, "GET", "/api/sample?size=200")
        after = {row["id"]: row for row in payload["items"]}
        expected = {r["id"]: r for r in SCENARIO_ROWS}
        expected[5] = {"id": 5, "status": "草稿", "pending": True, "abnormal": False, **LATE_VALUES}
        check("切换后共 5 条", payload["total"] == 5 and set(after) == {1, 2, 3, 4, 5})
        mismatches = [rid for rid, exp in expected.items() if after.get(rid) != exp]
        check("切换后编号/字段/值/状态逐条一致", not mismatches, f"mismatch ids={mismatches}")

        con = sqlite3.connect(db)
        try:
            table_count = con.execute("SELECT COUNT(*) FROM sample_records").fetchone()[0]
            distinct = con.execute("SELECT COUNT(DISTINCT id) FROM sample_records").fetchone()[0]
            raw = {int(rid): json.loads(data) for rid, data in
                   con.execute("SELECT id, data FROM sample_records")}
            dup_rows = con.execute(
                "SELECT id FROM sample_records WHERE code=? ORDER BY id", (DUP_CODE,)
            ).fetchall()
        finally:
            con.close()
        check("逐记录表每 id 仅一行（迟到行未回放成两条）", table_count == 5 == distinct)
        check("同名编号在逐记录表仍是两条不同身份", [r[0] for r in dup_rows] == [1, 4])
        check("逐记录表完整 JSON 与源记录相等", all(raw[rid] == exp for rid, exp in expected.items()))

        # ---- 7. 标本来源清单 + 数字身份引用双向回查 -----------------------
        _, sources = http_request(port, "GET", "/api/specimen/sources")
        check("标本来源清单 5 项", sources.get("total") == 5 and len(sources.get("items", [])) == 5)
        src_by_id = {item["id"]: item for item in sources["items"]}
        check("来源清单同名两条带数字 ID 消歧标签",
              {i for i in (1, 4) if "数字ID" in src_by_id[i].get("display_label", "")} == {1, 4}
              and src_by_id[1]["duplicate_code"] is True)

        _, amb = http_request(port, "POST", "/api/specimen", {
            "values": {"标本编号": "SPEC-AMB", "来源样本": DUP_CODE, "制作方法": "石蜡切片"},
        })
        check("同名编号仅传文本被拒并返回候选", amb.get("ok") is False
              and {c["id"] for c in amb.get("candidates", [])} == {1, 4},
              json.dumps(amb, ensure_ascii=False)[:300])

        _, bad = http_request(port, "POST", "/api/specimen", {
            "values": {"标本编号": "SPEC-BAD", "来源样本": LATE_CODE, "来源样本ID": 999,
                       "制作方法": "石蜡"},
        })
        check("不存在的数字身份被拒", bad.get("ok") is False and "999" in bad.get("message", ""))

        _, created_spec = http_request(port, "POST", "/api/specimen", {
            "values": {
                "标本编号": "SPEC-ACC-001",
                "来源样本": LATE_CODE,
                "来源样本ID": 5,  # 经办人选定迟到的第三笔（数字身份）
                "制作方法": "石蜡包埋切片",
                "保存位置": "标本柜A-01",
                "负责人": "标本经办人",
                "附注": "本次来源采用迁移迟到的第 5 笔样本",
            },
        })
        check("标本登记引用成功", created_spec.get("ok") is True,
              json.dumps(created_spec, ensure_ascii=False)[:300])
        spec = created_spec["entry"]
        spec_id = spec["id"]
        check("标本记录落了数字身份并回写实际编号",
              spec.get("来源样本ID") == 5 and spec.get("来源样本") == LATE_CODE)

        _, source_view = http_request(port, "GET", f"/api/specimen/{spec_id}/source")
        check("标本侧回查来源且身份核验一致",
              source_view.get("identity_verified") is True
              and source_view.get("code_matches") is True
              and source_view.get("source_sample_id") == 5
              and source_view.get("source", {}).get("负责人") == "钱七",
              json.dumps(source_view, ensure_ascii=False)[:300])

        _, refs = http_request(port, "GET", "/api/sample/5/specimens")
        check("样本侧回查到该标本引用", refs.get("total") == 1
              and refs["items"][0]["id"] == spec_id)

        _, spec_list = http_request(port, "GET", "/api/specimen?size=200")
        linked = [r for r in spec_list["items"] if r["id"] == spec_id]
        check("标本列表中两边数据一致", bool(linked) and linked[0].get("来源样本ID") == 5)

        # ---- 8. 回滚后不得把台账解释成空，再切回 --------------------------
        rb = cli(db, "rollback")
        rb_receipt = rb.get("receipt", rb)
        check("CLI 回滚到旧台账相位", rb.get("ok") is True and rb_receipt["phase"] == "rolled_back")
        _, payload = http_request(port, "GET", "/api/sample?size=200")
        check("回滚后 HTTP 仍读到完整 5 条旧台账（非空台账）",
              payload["total"] == 5 and {r["id"] for r in payload["items"]} == {1, 2, 3, 4, 5})
        recut = cli(db, "cutover")
        check("回滚后可重新原子切换", recut.get("ok") is True and recut.get("receipt", recut)["phase"] == "cutover")
        _, payload = http_request(port, "GET", "/api/sample?size=200")
        check("重新切换后仍为 5 条且无重复", payload["total"] == 5)

        # ---- 9. 无 sample 台账行的库必须被拒绝 ---------------------------
        empty_db = workdir / "empty-ledger.sqlite3"
        con = sqlite3.connect(empty_db)
        con.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        con.execute("INSERT INTO modules VALUES ('project', '[]')")
        con.commit()
        con.close()
        rejected = cli(empty_db, "run", expect_ok=False, use_env_db=False)
        check("缺少 sample 来源台账时迁移被拒绝",
              rejected.get("ok") is False and "缺少 sample" in rejected.get("message", ""),
              json.dumps(rejected, ensure_ascii=False)[:200])
        # 拒绝后该库不得被 CLI 补进种子 sample（种子冒充防线）。
        con = sqlite3.connect(empty_db)
        try:
            sample_row = con.execute(
                "SELECT records FROM modules WHERE name='sample'"
            ).fetchone()
            target_count = con.execute("SELECT COUNT(*) FROM sample_records").fetchone()[0]
        finally:
            con.close()
        check("被拒绝的无来源库没有被种子数据补写", sample_row is None and target_count == 0)

    finally:
        if server is not None:
            stop_server(server, log)

    failed = [name for name, ok, _ in checks if not ok]
    print("\n" + "=" * 64)
    print(f"验收检查 {len(checks) - len(failed)}/{len(checks)} 通过")
    if failed:
        print("失败项：")
        for name in failed:
            print("  -", name)
        print(f"演练目录保留在：{workdir}（可复查数据库与 uvicorn 日志）")
        return 1
    print("全部验收场景通过 ✅")
    print(f"演练目录：{workdir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
