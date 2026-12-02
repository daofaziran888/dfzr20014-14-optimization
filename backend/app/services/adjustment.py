"""履约考核差额待办（已审定期间的改分事项）领域服务。

核并回执修正了重复扣分后，若对应考核周期的考核报告已经「已确认/已审定」，
系统不直接改写已定稿分数，而是生成一条「差额待办」（改分事项）留待复核：

- ``待复核``：核并回执驱动的拟调整得分与原得分的差额；
- ``采纳改分``：把拟得分回写原考核报告并升版本，待办置为已采纳；
- ``驳回改分``：保留原审定分数，待办置为已驳回。

同一改分指纹重复提交只返回同一条待办，保证断线重试不产生重复待办。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

ADJUSTMENT_MODULE = "score_adjustment"
PERFORMANCE_MODULE = "performance"


def reward_for_score(score: float) -> str:
    """与 PerformanceService 一致的奖惩建议阈值。"""
    if score >= 90:
        return "建议续签并上调合同单价5%"
    if score >= 75:
        return "维持现有合作"
    if score >= 60:
        return "约谈整改，暂缓新单分配"
    return "建议终止合作"


def adjustment_fingerprint(*, carrier: str, period: str, base_id: int, accident_keys: list[str]) -> str:
    basis = "|".join([
        carrier.strip(), period.strip(), str(base_id),
        ",".join(sorted(accident_keys)),
    ])
    return "ADJFP-" + hashlib.sha256(basis.encode("utf-8")).hexdigest()[:20]


class ScoreAdjustmentService(BaseModuleService):
    MODULE = ADJUSTMENT_MODULE
    ENTITY = "差额待办"
    OPERATION_TERM = "复核改分"
    LIST_FIELDS = [
        "改分编号", "考核周期", "承运商", "原考核编号", "原综合得分",
        "拟调整得分", "差额", "差额方向", "待办状态", "触发回执",
        "关联事故", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["考核周期", "承运商"]
    STATUS_ORDER = ["待复核", "已采纳", "已驳回"]
    ACTION_RULES = {"采纳改分": "已采纳", "驳回改分": "已驳回"}
    NEGATIVE_ACTIONS = ["驳回改分"]

    def find_pending(self, fingerprint: str) -> dict[str, Any] | None:
        for row in store.rows(self.MODULE):
            if row.get("改分指纹") == fingerprint and row.get("status") == "待确认":
                return row
        return None

    def create_adjustment(
        self,
        *,
        carrier: str,
        period: str,
        base_report: dict[str, Any],
        proposed_score: float,
        penalty: int,
        lines: list[dict[str, Any]],
        receipt_numbers: list[str],
        fingerprint: str,
        operator: str = "系统核并",
    ) -> dict[str, Any]:
        """在当前事务缓存中追加一条差额待办（由调用方的 store.edit 统一提交）。"""
        rows = store.rows(self.MODULE)
        adj_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        old_score = float(base_report.get("综合得分", 0) or 0)
        delta = round(proposed_score - old_score, 1)
        direction = "上调" if delta > 0 else ("下调" if delta < 0 else "持平")
        accident_ids = [str(line.get("事故编号")) for line in lines]
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        row = {
            "id": adj_id,
            "改分编号": f"ADJ-{adj_id:04d}",
            "登记编号": f"ADJ-{adj_id:04d}",
            "考核周期": period,
            "承运商": carrier,
            "原考核id": base_report.get("id"),
            "原考核编号": base_report.get("登记编号"),
            "原综合得分": old_score,
            "原扣分": base_report.get("扣分合计"),
            "拟调整得分": proposed_score,
            "拟扣分": penalty,
            "差额": delta,
            "差额方向": direction,
            "待办状态": "待复核",
            "改分指纹": fingerprint,
            "触发回执": receipt_numbers,
            "关联事故": accident_ids,
            "扣分明细": lines,
            "生成时间": now,
            "复核人": None,
            "复核时间": None,
            "负责人": operator,
            "生效版本": "v1",
            "备注说明": (
                f"核并回执 {('、'.join(receipt_numbers))} 修正重复扣分："
                f"原审定得分 {old_score} → 核并后拟得分 {proposed_score}（{direction}{abs(delta)}），"
                "已审定期间不直接改分，留待复核"
            ),
            "status": "待确认",
            "pending": True,
            "abnormal": False,
        }
        rows.append(row)
        return row

    def review(self, adjustment_id: int, decision: str, reviewer: str = "复核主管") -> tuple[dict[str, Any] | None, str]:
        """复核差额待办：采纳则把拟得分回写原审定报告并升版本。"""
        decision_norm = str(decision or "").strip()
        if decision_norm in ("采纳", "采纳改分", "通过", "adopt", "approve", "yes"):
            adopt = True
        elif decision_norm in ("驳回", "驳回改分", "拒绝", "reject", "deny", "no"):
            adopt = False
        else:
            return None, f"复核结论必须为「采纳」或「驳回」，收到：{decision}"

        with store.edit(self.MODULE):
            adj = store.find(self.MODULE, adjustment_id)
            if adj is None:
                return None, f"差额待办 {adjustment_id} 不存在"
            if adj.get("status") != "待确认" or adj.get("待办状态") != "待复核":
                return None, f"差额待办 {adj.get('改分编号')} 已复核，不能重复处理"
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            adj["复核人"] = reviewer
            adj["复核时间"] = now

            if adopt:
                adj["status"] = "已采纳"
                adj["pending"] = False
                adj["待办状态"] = "已采纳"
                base_id = adj.get("原考核id")
                base = store.find(PERFORMANCE_MODULE, int(base_id)) if base_id else None
                if base is not None:
                    old_version = str(base.get("生效版本", "v1"))
                    match = re.match(r"v?(\d+)", old_version)
                    new_version = f"v{int(match.group(1)) + 1}" if match else "v2"
                    base["综合得分"] = adj["拟调整得分"]
                    base["奖惩建议"] = reward_for_score(float(adj["拟调整得分"]))
                    base["生效版本"] = new_version
                    base["改分记录"] = [
                        *base.get("改分记录", []),
                        {
                            "待办编号": adj["改分编号"],
                            "复核人": reviewer,
                            "复核时间": now,
                            "原得分": adj["原综合得分"],
                            "新得分": adj["拟调整得分"],
                            "差额": adj["差额"],
                            "触发回执": adj.get("触发回执", []),
                        },
                    ]
                    base["备注说明"] = (
                        f"{base.get('备注说明', '')}｜核并改分已采纳({adj['改分编号']})："
                        f"{adj['原综合得分']}→{adj['拟调整得分']}"
                    )
                msg = f"已采纳改分事项 {adj['改分编号']}，原考核报告已更新并升版本"
            else:
                adj["status"] = "已驳回"
                adj["pending"] = False
                adj["待办状态"] = "已驳回"
                msg = f"已驳回改分事项 {adj['改分编号']}，原审定分数保持不变"
            return adj, msg
