"""样本登记领域服务：字段、状态和动作来自业务配置。

存储不再固定走 ``modules`` 里的整份 JSON：样本模块经过在线迁移与原子切换后，
由 :class:`app.sample_store.SampleRecordGateway` 路由到 ``sample_records``
逐记录表；切换前（含复制中、中止、回滚）仍读写旧 JSON 台账。两种后端对外
返回的记录结构完全一致，原始 id、字段与状态原样保留。
"""
from __future__ import annotations

from typing import Any

from app.sample_store import SampleRecordGateway, sample_gateway
from app.services.base import (
    BaseModuleService,
    apply_status_action,
    build_record_entry,
    filter_module_rows,
    missing_required_fields,
    paginate_rows,
)


class SampleService(BaseModuleService):
    MODULE = "sample"
    ENTITY = "样本"
    OPERATION_TERM = "样本确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["样本编号", "样本类型", "采集日期", "保存条件", "负责人", "附注"]
    REQUIRED_FIELDS = ["样本编号", "样本类型", "采集日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"样本确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def __init__(self, gateway: SampleRecordGateway | None = None):
        # 注册表使用全局网关；隔离测试可注入绑定临时库的网关。
        self._gateway = gateway or sample_gateway

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = filter_module_rows(
            list(self._gateway.rows()),
            filters=filters,
            keyword=keyword,
            status=status,
            list_fields=self.LIST_FIELDS,
        )
        total = len(rows)
        return paginate_rows(rows, page, size), total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return self._gateway.get(entry_id)

    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        missing = missing_required_fields(values, self.REQUIRED_FIELDS)
        if missing:
            return None, missing
        with self._gateway.write_session() as session:
            entry = build_record_entry(
                values,
                next_id=session.next_id(),
                list_fields=self.LIST_FIELDS,
                initial_status=self.STATUS_ORDER[0],
            )
            session.save_entry(entry)
            self.after_create(entry)
            return entry, []

    def run_action(
        self, entry_id: int, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        with self._gateway.write_session() as session:
            entry = session.get(entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            error = apply_status_action(
                entry,
                action,
                entity=self.ENTITY,
                module=self.MODULE,
                status_order=self.STATUS_ORDER,
                action_rules=self.ACTION_RULES,
                negative_actions=self.NEGATIVE_ACTIONS,
                action_hold=self.ACTION_HOLD,
                rows_provider=lambda source: self._gateway.rows(),
            )
            if error is not None:
                return None, error
            session.save_entry(entry)
            self.after_action(entry, action)
            return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        rows = list(self._gateway.rows())
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
