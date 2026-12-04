"""实验记录协作台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health

样本登记迁移：启动时只做回执恢复（把异常中断的复制标记为 paused），
不会自动切换存储；迁移/续跑/切换通过 ``app.migration`` CLI 或
``/api/admin/migrations/sample/*`` 接口显式执行。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.migration import MigrationManager
from app.routers import ROUTERS
from app.store import store


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 重开应用时依据库里的回执/检查点恢复迁移相位；不触碰业务数据。
    try:
        MigrationManager(store.path).recover_on_startup()
    except Exception:  # noqa: BLE001 - 恢复失败不应阻止应用启动，状态接口可查
        pass
    yield


app = FastAPI(title="实验记录协作台", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪，并回报样本迁移相位。"""
    phase = "not_started"
    try:
        status = MigrationManager(store.path).status()
        phase = str(status.get("phase", "not_started"))
    except Exception:  # noqa: BLE001 - 健康检查不因迁移状态读取失败而报错
        phase = "unknown"
    return {
        "ok": True,
        "app": settings.app_name,
        "modules": len(store.module_names()),
        "sample_migration_phase": phase,
    }


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配；迁移/来源路由在 ROUTERS 中排在
# 通用资源路由之前，以保证 /api/sample/sources 等精确路径优先。
for module in ROUTERS:
    app.include_router(module.router)
