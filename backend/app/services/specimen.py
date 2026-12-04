"""标本制作领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

标本的「来源样本」在迁移后以样本的**数字身份 id** 为准：登记时提交
``来源样本ID``（或能唯一确定的展示编号），服务端解析并把实际样本的
``样本编号`` 回写到 ``来源样本`` 字段，同时保留 ``来源样本ID`` 与核验标记。
同一个展示编号对应多条不同来源样本时，只传编号会被拒绝并返回候选，
必须按数字 id 选择——这正是旧库同名编号风险的防线。
"""
from __future__ import annotations

from typing import Any

from app.errors import BusinessError
from app.services.base import BaseModuleService
from app.store import store


class SpecimenService(BaseModuleService):
    MODULE = "specimen"
    ENTITY = "标本制作"
    OPERATION_TERM = "标本确认"
    ACTION_HOLD = None
    LIST_FIELDS = ["标本编号", "来源样本", "制作方法", "保存位置", "负责人", "附注"]
    REQUIRED_FIELDS = ["标本编号", "来源样本", "制作方法"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"标本确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _sample_service(self):
        # 延迟导入避免 services 包初始化时的循环依赖。
        from app.services import service_for

        return service_for("sample")

    def source_options(self) -> list[dict[str, Any]]:
        """标本来源清单：样本登记的全量记录（迁移前后均经样本网关读取）。"""
        rows, _ = self._sample_service().list_entries(page=1, size=1_000_000)
        code_counts: dict[str, int] = {}
        for row in rows:
            code = str(row.get("样本编号") or "")
            code_counts[code] = code_counts.get(code, 0) + 1
        options: list[dict[str, Any]] = []
        for row in rows:
            code = str(row.get("样本编号") or "")
            duplicate = code_counts.get(code, 0) > 1
            label = f"{code}（数字ID {row['id']}）"
            if duplicate:
                label += f" · 同名编号 {code_counts[code]} 条之一：{row.get('样本类型', '')}/{row.get('负责人', '')}"
            options.append(
                {**row, "display_label": label, "duplicate_code": duplicate}
            )
        return options

    def resolve_source(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, int | None]:
        """把登记表单里的来源解析成唯一的样本数字身份。

        返回 ``(sample_row, sample_id)``；纯文本编号无法唯一确定时抛
        :class:`BusinessError` 并附带候选；显式 ID 不存在同样报错。
        完全没有来源信息时返回 ``(None, None)``，交由必填校验处理。
        """
        sample_service = self._sample_service()
        raw_id = (
            values.get("来源样本ID")
            or values.get("source_sample_id")
            or values.get("source_id")
        )
        text = str(values.get("来源样本") or "").strip()

        if raw_id not in (None, ""):
            try:
                sample_id = int(raw_id)
            except (TypeError, ValueError) as exc:
                raise BusinessError(
                    f"来源样本ID必须是数字身份，收到无法解析的值：{raw_id!r}"
                ) from exc
            sample = sample_service.get_entry(sample_id)
            if sample is None:
                raise BusinessError(
                    f"来源样本数字身份 ID={sample_id} 在样本登记中不存在，"
                    "无法校验实际来源"
                )
            return sample, sample_id

        if text:
            all_rows, _ = sample_service.list_entries(page=1, size=1_000_000)
            matches = [
                row for row in all_rows
                if str(row.get("样本编号") or "").strip() == text
            ]
            if len(matches) == 1:
                return matches[0], int(matches[0]["id"])
            if len(matches) > 1:
                candidates = [
                    {
                        "id": int(row["id"]),
                        "样本编号": row.get("样本编号"),
                        "样本类型": row.get("样本类型"),
                        "采集日期": row.get("采集日期"),
                        "负责人": row.get("负责人"),
                        "状态": row.get("status"),
                        "display_label": f"{row.get('样本编号')}（数字ID {row['id']}）",
                    }
                    for row in matches
                ]
                raise BusinessError(
                    f"展示编号「{text}」对应 {len(matches)} 条不同来源样本"
                    "（旧库同名编号），不能仅凭编号选定；请按数字身份选择，"
                    "即提交 来源样本ID",
                    candidates=candidates,
                )
        return None, None

    def create_entry(
        self, values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        # 来源解析在开写事务前完成：歧义/坏 ID 直接作为业务错误返回。
        sample, link_id = self.resolve_source(values)
        with store.edit(self.MODULE):
            entry, missing = self._create_entry(values)
            if entry is not None and link_id is not None and sample is not None:
                # 数字身份落库为关联键，展示编号以样本实际值回写，两边可对账。
                entry["来源样本ID"] = link_id
                entry["来源样本"] = sample.get("样本编号", entry.get("来源样本"))
                entry["来源身份核验"] = "已按数字ID核验"
            return entry, missing

    def source_of(self, specimen_id: int) -> dict[str, Any] | None:
        """标本侧回查：返回标本记录、其引用的样本及数字身份核验结果。"""
        specimen = self.get_entry(specimen_id)
        if specimen is None:
            return None
        link_raw = specimen.get("来源样本ID")
        sample = None
        identity_verified = False
        code_matches = False
        if link_raw not in (None, ""):
            try:
                link_id = int(link_raw)
            except (TypeError, ValueError):
                link_id = None
            if link_id is not None:
                sample = self._sample_service().get_entry(link_id)
                if sample is not None:
                    identity_verified = True
                    code_matches = str(sample.get("样本编号") or "") == str(
                        specimen.get("来源样本") or ""
                    )
        return {
            "specimen": specimen,
            "source_sample_id": link_id if link_raw not in (None, "") else None,
            "source": sample,
            "identity_verified": identity_verified,
            "code_matches": code_matches,
        }

    def specimens_for_sample(self, sample_id: int) -> list[dict[str, Any]]:
        """样本侧回查：所有以数字 ID 引用该样本的标本记录。"""
        rows, _ = self.list_entries(page=1, size=1_000_000)
        linked: list[dict[str, Any]] = []
        for row in rows:
            raw = row.get("来源样本ID")
            if raw in (None, ""):
                continue
            try:
                if int(raw) == int(sample_id):
                    linked.append(row)
            except (TypeError, ValueError):
                continue
        return linked
