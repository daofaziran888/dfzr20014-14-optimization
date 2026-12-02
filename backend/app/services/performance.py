"""履约考核领域服务：综合运力评分、异常事件、签收时效对承运商进行周期性考核。

新链路 ``assess_from_receipts`` 接收异常核并回执，按回执中的 ``扣分关联``
逐起关联本次扣分的运输事故（稳定事故编号去重）：

* 同一核并组的重复上报至多扣一次，12:00 独立货损等独立事故保留独立扣分；
* 同一份回执重复提交（断线重试）按考核指纹幂等，不重复计分；
* 若该承运商+周期已有「已确认/已审定」报告，不改写定稿分数，而是生成
  一条留待复核的差额待办（score_adjustment）。

旧的 ``evaluate_carrier`` 保留逐条计数口径，供既有流程与测试使用。
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services.rating import RatingService
from app.services.incident import IncidentService
from app.services.merge import MergeService, PENALTY_PER_ACCIDENT
from app.services.adjustment import ScoreAdjustmentService, adjustment_fingerprint, reward_for_score
from app.store import store


class PerformanceService(BaseModuleService):
    MODULE = "performance"
    ENTITY = "考核报告"
    OPERATION_TERM = "审定考核"
    ACTION_HOLD = None
    LIST_FIELDS = ["考核周期", "承运商", "综合得分", "奖惩建议", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["考核周期", "承运商", "综合得分"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审定考核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def evaluate_carrier(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        """基于运力评分和异常事件计算承运商综合性考核得分并生成报告（逐条计数旧口径）。"""
        rating_svc = RatingService()
        incident_svc = IncidentService()

        rating_score = rating_svc.get_composite_score(carrier_name)
        # Check incident count for all waybills
        waybill_rows = store.rows("waybill")
        total_incidents = 0
        for wb in waybill_rows:
            total_incidents += incident_svc.count_incidents(wb.get("id", 0))

        # Composite = rating 70% - incident penalty (max 30% deduction)
        incident_penalty = min(total_incidents * PENALTY_PER_ACCIDENT, 30)
        composite = round(rating_score * 0.70 + (100 - incident_penalty) * 0.30, 1)

        reward = reward_for_score(composite)

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": entry_id,
                "考核周期": period,
                "承运商": carrier_name,
                "综合得分": composite,
                "奖惩建议": reward,
                "登记编号": f"PERF-{entry_id:04d}",
                "负责人": "系统",
                "生效版本": "v1",
                "备注说明": f"评分配置:评分配置{rating_score} 异常:{total_incidents}条",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            rows.append(entry)
            return entry

    # ── 核并回执驱动的考核审定 ─────────────────────────────────────────

    def assess_from_receipts(
        self,
        carrier: str,
        period: str,
        receipt_refs: list[Any],
        *,
        auto_approve: bool = True,
        operator: str = "系统考核",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """接收异常核并回执，逐起关联事故生成/审定考核报告。

        返回 ``{mode, assessment, adjustment, deduction_lines, score, ...}``。
        """
        carrier = str(carrier or "").strip()
        period = str(period or "").strip()
        if not carrier:
            raise ValueError("缺少承运商（承运商/carrier）")
        if not period:
            raise ValueError("缺少考核周期（考核周期/period）")
        if not receipt_refs:
            raise ValueError("缺少异常核并回执引用（回执编号/批次号/回执id）")

        merge_svc = MergeService()
        receipts: list[dict[str, Any]] = []
        for ref in receipt_refs:
            receipt = merge_svc.get_receipt(ref)
            if receipt is None:
                raise LookupError(f"异常核并回执不存在：{ref}")
            receipts.append(receipt)

        # 按稳定事故编号跨回执去重：同一事故在多份回执（含重传回执）中只扣一次。
        units: dict[str, dict[str, Any]] = {}
        receipt_numbers: list[str] = []
        for receipt in receipts:
            no = receipt.get("回执编号") or str(receipt.get("id"))
            if no not in receipt_numbers:
                receipt_numbers.append(no)
            for line in receipt.get("扣分关联", []):
                aid = str(line.get("事故编号"))
                if aid not in units:
                    merged = dict(line)
                    merged["来源回执"] = list(line.get("来源回执", []) or [no])
                    units[aid] = merged
                else:
                    existing = units[aid]
                    for src in line.get("来源回执", []):
                        if src not in existing["来源回执"]:
                            existing["来源回执"].append(src)
                    existing["涉及报告数"] = max(
                        int(existing.get("涉及报告数", 1)), int(line.get("涉及报告数", 1)))
                    existing["凭证数"] = int(existing.get("凭证数", 0)) + int(line.get("凭证数", 0))
                    for reporter in line.get("上报人", []):
                        if reporter not in existing.setdefault("上报人", []):
                            existing["上报人"].append(reporter)

        lines = sorted(units.values(), key=lambda l: (str(l.get("发生时间", "")), str(l.get("事故编号", ""))))
        penalty = min(sum(int(line.get("扣分", PENALTY_PER_ACCIDENT)) for line in lines), 30)
        rating_score = RatingService().get_composite_score(carrier)
        composite = round(rating_score * 0.70 + (100 - penalty) * 0.30, 1)
        reward = reward_for_score(composite)
        accident_keys = sorted(str(line.get("事故编号")) for line in lines)
        content_fp = hashlib.sha256(
            "|".join([carrier, period, ",".join(accident_keys), str(penalty)]).encode("utf-8")
        ).hexdigest()[:24]

        result: dict[str, Any] = {
            "ok": True,
            "carrier": carrier,
            "period": period,
            "receipts": receipt_numbers,
            "deduction_lines": lines,
            "accident_count": len(lines),
            "penalty": penalty,
            "rating_score": rating_score,
            "score": composite,
            "reward": reward,
            "request_id": request_id,
        }

        with store.edit(self.MODULE):
            perf_rows = store.rows(self.MODULE)
            approved = [
                r for r in perf_rows
                if str(r.get("承运商", "")) == carrier
                and str(r.get("考核周期", "")) == period
                and r.get("status") == "已确认"
            ]

            if approved:
                base = max(approved, key=lambda r: int(r.get("id", 0)))
                # 幂等：原审定报告本身就是由同一批核并结论生成的。
                if base.get("考核指纹") == content_fp or set(base.get("核并回执编号", [])) & set(receipt_numbers):
                    base["扣分明细"] = lines
                    base["扣分合计"] = penalty
                    result.update({
                        "mode": "本轮考核已审定(幂等返回)",
                        "assessment": base,
                        "adjustment": None,
                    })
                    return result

                adj_fp = adjustment_fingerprint(
                    carrier=carrier, period=period, base_id=int(base.get("id", 0)),
                    accident_keys=accident_keys,
                )
                adj_svc = ScoreAdjustmentService()
                existing_adj = adj_svc.find_pending(adj_fp)
                if existing_adj is not None:
                    result.update({
                        "mode": "已审定期间-差额待办(幂等返回)",
                        "assessment": base,
                        "adjustment": existing_adj,
                    })
                    return result

                adj = adj_svc.create_adjustment(
                    carrier=carrier,
                    period=period,
                    base_report=base,
                    proposed_score=composite,
                    penalty=penalty,
                    lines=lines,
                    receipt_numbers=receipt_numbers,
                    fingerprint=adj_fp,
                    operator=operator,
                )
                result.update({
                    "mode": "已审定期间-保留改分待复核",
                    "assessment": base,
                    "adjustment": adj,
                })
                return result

            # 周期内尚无审定报告：新建或更新本轮考核报告。
            draft = next(
                (r for r in perf_rows
                 if str(r.get("承运商", "")) == carrier
                 and str(r.get("考核周期", "")) == period
                 and r.get("status") in ("草稿", "待确认")),
                None,
            )
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            if draft is not None:
                entry = draft
            else:
                entry_id = max((int(r.get("id", 0)) for r in perf_rows), default=0) + 1
                entry = {
                    "id": entry_id,
                    "考核周期": period,
                    "承运商": carrier,
                    "登记编号": f"PERF-{entry_id:04d}",
                    "负责人": operator,
                    "生效版本": "v1",
                    "status": "草稿",
                    "pending": True,
                    "abnormal": False,
                }
                perf_rows.append(entry)

            entry["综合得分"] = composite
            entry["奖惩建议"] = reward
            entry["扣分明细"] = lines
            entry["核并回执编号"] = receipt_numbers
            entry["考核指纹"] = content_fp
            entry["扣分事故数"] = len(lines)
            entry["扣分合计"] = penalty
            entry["运力评分"] = rating_score
            entry["评分构成"] = (
                f"运力综合评分 {rating_score}×70% + (100-核并扣分 {penalty})×30%"
                f" = {composite}"
            )
            entry["备注说明"] = (
                f"核并回执 {'、'.join(receipt_numbers)} 逐起关联 {len(lines)} 起运输事故；"
                f"重复事件已去重，扣分合计 {penalty} 分"
            )
            if auto_approve:
                entry["status"] = "已确认"
                entry["pending"] = False
                entry["审定人"] = operator
                entry["审定时间"] = now
                mode = "批量核并与考核审定已同时完成"
            else:
                entry["status"] = "待确认"
                entry["pending"] = True
                mode = "考核报告已生成待审定"
            result.update({"mode": mode, "assessment": entry, "adjustment": None})
            return result
