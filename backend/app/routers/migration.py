"""样本迁移的运维接口：状态回执、复制、续跑、中止、回滚与原子切换。

这些接口与 ``python -m app.migration`` CLI 共用同一个
:class:`app.migration.MigrationManager`，因此 HTTP 演练、CLI 演练和
验收脚本看到的是同一套回执与检查点。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body
from pydantic import BaseModel

from app.migration import MigrationError, MigrationManager
from app.store import store

router = APIRouter(prefix="/api/admin/migrations/sample", tags=["样本迁移"])


class RunPayload(BaseModel):
    stop_after: int | None = None
    delay: float = 0.0
    run_id: str | None = None
    reason: str | None = None


class ResumePayload(BaseModel):
    run_id: str | None = None
    receipt: str | None = None
    stop_after: int | None = None


class AbortPayload(BaseModel):
    run_id: str | None = None
    reason: str = "manual_abort"


class RollbackPayload(BaseModel):
    purge_target: bool = False
    reason: str = "manual_rollback"


def _manager() -> MigrationManager:
    # 与正在服务的全局 Store 同一个数据库文件（WORKBENCH_DB 或默认路径）。
    return MigrationManager(store.path)


def _error(exc: MigrationError) -> dict[str, Any]:
    return {"ok": False, "message": str(exc)}


@router.get("/status")
def migration_status() -> dict[str, Any]:
    return _manager().status()


@router.get("/receipt")
def migration_receipt(path: str | None = None) -> dict[str, Any]:
    manager = _manager()
    try:
        return {"ok": True, "receipt": manager.load_receipt(path)}
    except MigrationError as exc:
        return _error(exc)


@router.post("/run")
def migration_run(payload: RunPayload | None = Body(default=None)) -> dict[str, Any]:
    payload = payload or RunPayload()
    try:
        receipt = _manager().start_run(
            stop_after=payload.stop_after,
            delay=payload.delay,
            run_id=payload.run_id,
            reason=payload.reason,
        )
        return {"ok": True, "receipt": receipt.to_dict()}
    except MigrationError as exc:
        return _error(exc)


@router.post("/resume")
def migration_resume(payload: ResumePayload | None = Body(default=None)) -> dict[str, Any]:
    payload = payload or ResumePayload()
    try:
        receipt = _manager().resume(
            run_id=payload.run_id,
            receipt_path=payload.receipt,
            stop_after=payload.stop_after,
        )
        return {"ok": True, "receipt": receipt.to_dict()}
    except MigrationError as exc:
        return _error(exc)


@router.post("/abort")
def migration_abort(payload: AbortPayload | None = Body(default=None)) -> dict[str, Any]:
    payload = payload or AbortPayload()
    try:
        receipt = _manager().abort(run_id=payload.run_id, reason=payload.reason)
        return {"ok": True, "receipt": receipt.to_dict()}
    except MigrationError as exc:
        return _error(exc)


@router.post("/rollback")
def migration_rollback(payload: RollbackPayload | None = Body(default=None)) -> dict[str, Any]:
    payload = payload or RollbackPayload()
    try:
        receipt = _manager().rollback(
            purge_target=payload.purge_target, reason=payload.reason
        )
        return {"ok": True, "receipt": receipt.to_dict()}
    except MigrationError as exc:
        return _error(exc)


@router.post("/cutover")
def migration_cutover() -> dict[str, Any]:
    try:
        receipt = _manager().cutover()
        return {"ok": True, "receipt": receipt.to_dict()}
    except MigrationError as exc:
        return _error(exc)
