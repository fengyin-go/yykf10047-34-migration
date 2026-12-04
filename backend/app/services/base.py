"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

from typing import Any, Callable

from app.store import store


def filter_module_rows(
    rows: list[dict[str, Any]],
    *,
    filters: dict[str, str] | None,
    keyword: str | None,
    status: str | None,
    list_fields: list[str],
) -> list[dict[str, Any]]:
    """按字段包含、首字段关键词与状态过滤记录（与历史行为完全一致）。"""
    for field, expected in (filters or {}).items():
        if field in list_fields:
            rows = [
                row for row in rows
                if expected.casefold() in str(row.get(field, "")).casefold()
            ]
    if keyword and list_fields:
        field = list_fields[0]
        rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return rows


def paginate_rows(
    rows: list[dict[str, Any]], page: int, size: int
) -> list[dict[str, Any]]:
    start = (page - 1) * size
    return rows[start:start + size]


def missing_required_fields(
    values: dict[str, Any], required_fields: list[str]
) -> list[str]:
    return [
        field
        for field in required_fields
        if not str(values.get(field) or "").strip()
    ]


def build_record_entry(
    values: dict[str, Any],
    *,
    next_id: int,
    list_fields: list[str],
    initial_status: str,
) -> dict[str, Any]:
    """按统一契约构造一条新记录：保留数字 id、业务字段与状态标记。"""
    entry: dict[str, Any] = {"id": next_id}
    entry.update({field: values.get(field) for field in list_fields})
    entry["status"] = initial_status
    entry["pending"] = True
    entry["abnormal"] = False
    return entry


def apply_status_action(
    entry: dict[str, Any],
    action: str,
    *,
    entity: str,
    module: str,
    status_order: list[str],
    action_rules: dict[str, str],
    negative_actions: list[str],
    action_hold: dict[str, Any] | None,
    rows_provider: Callable[[str], list[dict[str, Any]]],
) -> str | None:
    """在 entry 上执行状态流转；成功返回 None，失败返回可读错误信息。

    调用方负责把修改后的 entry 持久化。``rows_provider(source_module)``
    用于跨模块 hold 校验，使逐记录网关模块也能复用同一套规则。
    """
    target = action_rules.get(action)
    if target is None:
        return f"动作「{action}」不属于{module}可执行范围"
    hold = action_hold
    if hold and action == hold['action']:
        field = hold['match_field']
        if not entry.get(field):
            return f"缺少{field}，无法核验"
        if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
               for row in rows_provider(hold['source'])):
            return hold['message']
    entry["status"] = target
    entry["pending"] = target not in ("已确认", status_order[-1])
    entry["abnormal"] = action in negative_actions
    return None


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        rows = filter_module_rows(
            rows,
            filters=filters,
            keyword=keyword,
            status=status,
            list_fields=self.LIST_FIELDS,
        )
        total = len(rows)
        return paginate_rows(rows, page, size), total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = missing_required_fields(values, self.REQUIRED_FIELDS)
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = build_record_entry(
            values,
            next_id=max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            list_fields=self.LIST_FIELDS,
            initial_status=self.STATUS_ORDER[0],
        )
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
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
            rows_provider=lambda source: store.rows(source),
        )
        if error is not None:
            return None, error
        self.after_action(entry, action)
        return entry, f"{self.ENTITY}已{action}"

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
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

    def after_create(self, entry):
        pass

    def after_action(self, entry, action):
        pass
