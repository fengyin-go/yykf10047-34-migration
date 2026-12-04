"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

迁移运维路由与来源清单路由必须在通用资源路由之前注册：
``/api/sample/sources`` 这类两段路径与 ``/api/{module}/{entry_id}``
同形，先注册的精确路由才能优先命中。
"""
from __future__ import annotations

from app.routers import migration as migration_router
from app.routers import resource, sources as sources_router

ROUTERS = [migration_router, sources_router, resource]
