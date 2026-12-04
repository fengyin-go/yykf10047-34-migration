"""样本来源清单与样本↔标本双向回查接口。

* ``GET /api/specimen/sources`` 与 ``GET /api/sample/sources`` 返回标本
  制作可选的来源登记清单（数据来自样本服务，迁移前后路由自动切换），
  同名展示编号的每条记录都带独立数字 id 与消歧标签。
* ``GET /api/specimen/{id}/source`` 从标本侧回查实际采用的样本并校验
  数字身份；``GET /api/sample/{id}/specimens`` 从样本侧回查引用它的标本。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.services import service_for

router = APIRouter(prefix="/api", tags=["样本来源与引用"])


def _specimen_service():
    service = service_for("specimen")
    if service is None:  # pragma: no cover - 注册表固定包含 specimen
        raise HTTPException(status_code=404, detail="未知业务模块：specimen")
    return service


def _sample_service():
    service = service_for("sample")
    if service is None:  # pragma: no cover - 注册表固定包含 sample
        raise HTTPException(status_code=404, detail="未知业务模块：sample")
    return service


@router.get("/sample/sources")
@router.get("/specimen/sources")
def list_sample_sources() -> dict:
    """标本来源清单：逐记录身份 + 展示编号 + 同名消歧信息。"""
    options = _specimen_service().source_options()
    return {"module": "sample", "total": len(options), "items": options}


@router.get("/sample/{entry_id}/specimens")
def sample_specimens(entry_id: int) -> dict:
    """样本侧：查找所有以数字 ID 引用该样本的标本记录。"""
    sample = _sample_service().get_entry(entry_id)
    if sample is None:
        raise HTTPException(status_code=404, detail=f"样本 {entry_id} 不存在或已归档")
    specimens = _specimen_service().specimens_for_sample(entry_id)
    return {"sample": sample, "sample_id": entry_id, "total": len(specimens), "items": specimens}


@router.get("/specimen/{entry_id}/source")
def specimen_source(entry_id: int) -> dict:
    """标本侧：回查来源样本并校验实际数字身份（id 与展示编号是否一致）。"""
    result = _specimen_service().source_of(entry_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"标本 {entry_id} 不存在或已归档")
    return result
