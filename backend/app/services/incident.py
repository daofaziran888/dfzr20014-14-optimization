"""异常事件领域服务：记录运输异常事件，确认后标记关联运单为异常。

批量核并（app.services.merge）会在不破坏原报告的前提下，为事件追加
上报人、上报渠道、原始凭证、核并组/事故编号等追溯字段；原报告始终保留，
已审定的原报告可通过通用资源接口与核并回执逐条回查。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class IncidentService(BaseModuleService):
    MODULE = "incident"
    ENTITY = "事件记录"
    OPERATION_TERM = "提交事件"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "事件类型", "异常类别", "关联运单", "发生时间", "处理措施",
        "上报人", "上报渠道", "来源编号", "佐证凭证",
        "核并组编号", "事故编号", "核并回执编号",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["事件类型", "关联运单", "发生时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交事件": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # 停装（车辆/仓库停止装车）是高频重复上报场景，纳入合法事件类型。
    VALID_TYPES = {"延误", "停装", "货损", "丢失", "拒收", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        event_type = str(values.get("事件类型", "")).strip()
        if event_type and event_type not in self.VALID_TYPES:
            valid_str = "、".join(sorted(self.VALID_TYPES))
            return f"事件类型必须为{valid_str}之一"
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "提交事件" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("关联运单", ""))
            with store.edit("waybill"):
                wb_rows = store.rows("waybill")
                for wb in wb_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["abnormal"] = True
                        break

    def count_incidents(self, waybill_id: int) -> int:
        """返回指定运单的异常事件数量（原始上报条数，不去重）。"""
        rows = store.rows(self.MODULE)
        return sum(1 for r in rows if str(r.get("关联运单")) == str(waybill_id))

    def count_dedup_accidents(self, waybill_id: int | str | None = None) -> int:
        """返回已核并事故数：按事故编号去重，未核并的有效报告各计一起。

        履约考核的新链路使用异常核并回执的扣分关联，本方法提供服务层
        便捷口径，避免把同一停装的司机/仓库重复上报当成多起事故。
        """
        accident_ids: set[str] = set()
        standalone = 0
        for r in store.rows(self.MODULE):
            if r.get("status") == "已撤回":
                continue
            if waybill_id is not None and str(r.get("关联运单", "")) != str(waybill_id):
                continue
            aid = r.get("事故编号")
            if aid:
                accident_ids.add(str(aid))
            elif r.get("核并组编号"):
                accident_ids.add(str(r["核并组编号"]))
            elif r.get("待核验"):
                continue
            else:
                standalone += 1
        return len(accident_ids) + standalone
