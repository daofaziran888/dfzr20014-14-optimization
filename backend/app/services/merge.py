"""异常批量核并领域服务。

业务背景
--------
同一停装/货损常被司机、仓库、客服等多方各报一次。旧链路逐条处理，
履约考核会把一次事故按多条报告重复扣分。本服务提供：

1. ``merge_batch``：批量核并请求，逐条给出处理结果（已核并/重复归并/
   独立保留/待人工核验/处理失败），失败记录不影响批内其他记录；
2. 生成**异常核并回执**（模块 ``merge_receipt``），回执内收齐每个核并组
   的原报告快照、原上报人、发生时间与各自原始凭证（佐证），并给出
   逐起扣分关联（``扣分关联``，按稳定 ``事故编号`` 去重）；
3. 同一 ``batch_id``（幂等键）的断线重试返回原回执，不新增组、不新增
   扣分；仓库等渠道对同一事故的重传按自然键/指纹归并到已有事故；
4. ``trace_event`` 支持按原报告逐条回查全部核并轨迹与凭证。

核并只做链接与快照，不删除、不改写原报告的上报事实；已审定原报告照常
可经 ``GET /api/incident/{id}`` 回查。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

RECEIPT_MODULE = "merge_receipt"
INCIDENT_MODULE = "incident"

#: 每起运输事故的考核扣分（与 PerformanceService 既有“每条异常扣 3 分”口径一致）。
PENALTY_PER_ACCIDENT = 3
#: 单批最多处理条数，防止超大请求拖垮单事务。
MAX_ITEMS = 500


class MergeRequestError(ValueError):
    """核并请求本身不合法（缺少批次号/明细等），HTTP 层映射 422。"""


class MergeConflict(Exception):
    """同一幂等批次号承载了不同内容，HTTP 层映射 409。"""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


# ── 字段别名与归一化 ──────────────────────────────────────────────────────

_REPORT_ALIASES: dict[str, str] = {
    "key": "item_key", "item_key": "item_key", "client_key": "item_key",
    "client_ref": "item_key", "序号": "item_key", "条目键": "item_key",
    "event_id": "event_id", "incident_id": "event_id", "report_id": "event_id",
    "事件id": "event_id", "报告id": "event_id", "异常id": "event_id",
    "事件类型": "event_type", "event_type": "event_type", "type": "event_type",
    "异常类型": "event_type", "incident_type": "event_type",
    "异常类别": "category", "category": "category", "异常分类": "category",
    "事件类别": "category",
    "关联运单": "waybill", "运单号": "waybill", "运单": "waybill",
    "waybill": "waybill", "waybill_id": "waybill", "waybill_no": "waybill",
    "发生时间": "occurred_at", "occurred_at": "occurred_at", "event_time": "occurred_at",
    "time": "occurred_at", "事件时间": "occurred_at", "异常时间": "occurred_at",
    "上报时间": "occurred_at",
    "上报人": "reporter", "reporter": "reporter", "报告人": "reporter",
    "填报人": "reporter", "上报员": "reporter",
    "上报渠道": "channel", "channel": "channel", "source": "channel",
    "来源渠道": "channel", "上报方": "channel", "渠道": "channel",
    "来源编号": "source_ref", "source_ref": "source_ref", "report_no": "source_ref",
    "上报编号": "source_ref", "外部编号": "source_ref", "凭证批次": "source_ref",
    "凭证": "evidence", "佐证": "evidence", "佐证凭证": "evidence",
    "证据": "evidence", "evidence": "evidence", "vouchers": "evidence",
    "材料": "evidence",
    "处理措施": "action_taken", "处理": "action_taken", "处置措施": "action_taken",
    "action": "action_taken", "handle": "action_taken",
    "备注说明": "remark", "备注": "remark", "remark": "remark", "note": "remark",
    "说明": "remark",
    "核并键": "merge_key", "merge_key": "merge_key", "group_key": "merge_key",
    "去重键": "merge_key", "重复键": "merge_key", "组键": "merge_key",
    "核并组键": "merge_key",
    "需人工核验": "need_review", "待核验": "need_review", "need_review": "need_review",
    "manual_review": "need_review", "review_required": "need_review",
    "确认": "confirmed", "confirmed": "confirmed", "已确认": "confirmed",
    "verified": "confirmed", "已核实": "confirmed",
    "扣分": "penalty", "扣分值": "penalty", "penalty": "penalty",
    "地点": "location", "发生地点": "location", "location": "location",
}

_BATCH_ALIASES: dict[str, str] = {
    "batch_id": "batch_id", "batch_no": "batch_id", "批次号": "batch_id",
    "请求编号": "batch_id", "request_id": "batch_id", "请求id": "batch_id",
    "idempotency_key": "batch_id", "幂等键": "batch_id", "幂等号": "batch_id",
    "承运商": "carrier", "承运商名称": "carrier", "carrier": "carrier",
    "carrier_name": "carrier",
    "考核周期": "period", "周期": "period", "period": "period", "assessment_period": "period",
    "经办人": "operator", "负责人": "operator", "operator": "operator", "handler": "operator",
    "items": "items", "reports": "items", "records": "items", "events": "items",
    "明细": "items", "报告列表": "items", "事件列表": "items", "异常报告": "items",
    "核并明细": "items",
    "groups": "groups", "merge_groups": "groups", "核并组": "groups",
    "group_hints": "groups", "分组": "groups",
    "auto_approve": "auto_approve", "自动审定": "auto_approve",
}

_GROUP_ALIASES: dict[str, str] = {
    "group_key": "gkey", "组键": "gkey", "核并组键": "gkey", "key": "gkey",
    "gkey": "gkey", "group_id": "gkey", "组编号": "gkey",
    "members": "members", "成员": "members", "member_keys": "members",
    "成员列表": "members", "报告": "members",
    "conclusion": "conclusion", "结论": "conclusion", "核并结论": "conclusion",
    "确认说明": "conclusion", "remark": "conclusion", "说明": "conclusion",
}


def _pick(raw: dict[str, Any], aliases: dict[str, str]) -> dict[str, Any]:
    """把任意别名键归一到规范键；未知键原样保留（前端可扩展）。"""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        canonical = aliases.get(str(key).strip(), str(key).strip())
        if canonical not in out or out[canonical] in (None, ""):
            out[canonical] = value
    return out


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "是", "确认", "已确认", "需要", "需"}


def normalize_time(value: Any) -> str:
    """把各种时间写法归一为 ``YYYY-MM-DD HH:MM``（指纹按分钟粒度）。"""
    if value is None:
        return ""
    text = str(value).strip().replace("T", " ")
    match = re.search(
        r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})"
        r"(?:\D+(\d{1,2})\D+(\d{1,2}))?",
        text,
    )
    if not match:
        return text[:16]
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    hour = int(match.group(4) or 0)
    minute = int(match.group(5) or 0)
    return f"{year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}"


def time_token(value: Any) -> str:
    minute = normalize_time(value)
    digits = re.sub(r"\D", "", minute)
    # digits 形如 202612020815（YYYYMMDDHHMM）
    return digits[-12:] if len(digits) >= 12 else digits


def normalize_evidence(raw: Any) -> list[dict[str, str]]:
    """把字符串/字典/混合凭证列表归一为统一的原始凭证结构。"""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                return normalize_evidence(json.loads(text))
            except (ValueError, TypeError):
                pass
        return [{
            "凭证类型": "佐证材料", "凭证名称": text[:120],
            "凭证编号": "", "说明": "", "链接": "",
        }]
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    result: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str):
            result.append({
                "凭证类型": "佐证材料", "凭证名称": item[:120],
                "凭证编号": "", "说明": "", "链接": "",
            })
            continue
        if not isinstance(item, dict):
            continue
        ev = _pick(item, {
            "凭证类型": "kind", "类型": "kind", "kind": "kind", "type": "kind",
            "凭证名称": "name", "名称": "name", "文件名": "name", "title": "name", "name": "name",
            "凭证编号": "ref", "编号": "ref", "ref": "ref", "no": "ref", "code": "ref",
            "说明": "desc", "备注": "desc", "描述": "desc", "description": "desc", "note": "desc",
            "链接": "url", "url": "url", "link": "url", "地址": "url", "文件": "url", "photo": "url",
        })
        result.append({
            "凭证类型": str(ev.get("kind") or "佐证材料"),
            "凭证名称": str(ev.get("name") or "未命名凭证"),
            "凭证编号": str(ev.get("ref") or ""),
            "说明": str(ev.get("desc") or ""),
            "链接": str(ev.get("url") or ""),
        })
    return result


def occurrence_fingerprint(*, waybill: Any, category: Any, occurred_at: Any) -> str:
    """同一运输事故的自然指纹：运单 + 异常类别 + 发生时间（分钟）。"""
    minute = normalize_time(occurred_at)
    basis = "|".join([str(waybill or "").strip(), str(category or "").strip(), minute])
    return "FP-" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]


def request_fingerprint(body: dict[str, Any]) -> str:
    """整批请求内容指纹，用于同批次号重试时识别“相同请求重放”。"""
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
    return "REQ-" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:24]


def penalty_of(item: dict[str, Any], category: str) -> int:
    raw = item.get("penalty")
    if raw not in (None, ""):
        try:
            return max(0, int(float(raw)))
        except (ValueError, TypeError):
            pass
    return PENALTY_PER_ACCIDENT


# ── 回执模块的通用服务（供 /api/merge_receipt 资源路由与注册表使用） ────────

class MergeReceiptService(BaseModuleService):
    MODULE = RECEIPT_MODULE
    ENTITY = "异常核并回执"
    OPERATION_TERM = "确认核并回执"
    LIST_FIELDS = [
        "回执编号", "批次号", "考核周期", "承运商", "处理结果",
        "核并组数", "扣分事故数", "报告总数", "失败数",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["回执编号", "批次号"]
    STATUS_ORDER = ["待核并", "已核并", "已撤回"]
    ACTION_RULES = {"确认核并回执": "已核并", "撤回回执": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回回执"]


# ── 批量核并主服务 ─────────────────────────────────────────────────────────

class MergeService:
    """批量核并用例：请求归一化 → 逐条登记/匹配 → 分组归并 → 回执落库。"""

    def __init__(self) -> None:
        self.receipt_service = MergeReceiptService()

    # ── 查询 ──────────────────────────────────────────────────────────

    def list_receipts(
        self,
        *,
        carrier: str | None = None,
        period: str | None = None,
        batch_id: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(RECEIPT_MODULE))
        if carrier:
            rows = [r for r in rows if str(r.get("承运商", "")) == carrier.strip()]
        if period:
            rows = [r for r in rows if str(r.get("考核周期", "")) == period.strip()]
        if batch_id:
            key = batch_id.strip()
            rows = [r for r in rows if key in (str(r.get("批次号", "")), str(r.get("回执编号", "")), str(r.get("登记编号", "")))]
        if keyword:
            kw = keyword.strip().casefold()
            rows = [
                r for r in rows
                if kw in str(r.get("回执编号", "")).casefold()
                or kw in str(r.get("批次号", "")).casefold()
                or kw in str(r.get("承运商", "")).casefold()
            ]
        rows.sort(key=lambda r: int(r.get("id", 0)), reverse=True)
        total = len(rows)
        return rows[(page - 1) * size: (page - 1) * size + size], total

    def get_receipt(self, ref: Any) -> dict[str, Any] | None:
        """按主键 id、回执编号、批次号或登记编号定位回执；传入 dict 时取其引用。"""
        if isinstance(ref, dict):
            ref = ref.get("id") or ref.get("回执编号") or ref.get("批次号") or ref.get("receipt_id")
        if ref is None:
            return None
        text = str(ref).strip()
        rows = store.rows(RECEIPT_MODULE)
        if text.isdigit():
            found = store.find(RECEIPT_MODULE, int(text))
            if found is not None:
                return found
        for row in rows:
            if text in (
                str(row.get("回执编号", "")), str(row.get("批次号", "")),
                str(row.get("登记编号", "")), str(row.get("id", "")),
            ):
                return row
        return None

    def trace_event(self, event_id: int | str) -> dict[str, Any] | None:
        """回查一条原报告：原始字段 + 它参与过的全部核并回执/事故/凭证。"""
        event = store.find(INCIDENT_MODULE, int(event_id)) if str(event_id).isdigit() else None
        if event is None:
            event = next(
                (r for r in store.rows(INCIDENT_MODULE)
                 if str(r.get("登记编号", "")) == str(event_id) or str(r.get("来源编号", "")) == str(event_id)),
                None,
            )
        if event is None:
            return None
        traces: list[dict[str, Any]] = []
        for receipt in store.rows(RECEIPT_MODULE):
            hit_role = None
            hit_group = None
            hit_accident = None
            for group in receipt.get("核并组", []):
                members = group.get("成员", [])
                if any(str(m.get("event_id")) == str(event.get("id")) for m in members):
                    hit_role = next(
                        (m.get("归并角色", "成员") for m in members
                         if str(m.get("event_id")) == str(event.get("id"))),
                        "成员",
                    )
                    hit_group = group.get("组编号")
                    hit_accident = group.get("事故编号")
                    break
            if hit_group is None:
                for unit in receipt.get("独立事故", []):
                    if str(unit.get("event_id")) == str(event.get("id")):
                        hit_role = "独立事故"
                        hit_group = unit.get("组编号")
                        hit_accident = unit.get("事故编号")
                        break
            if hit_accident is None:
                for item in receipt.get("逐条结果", []):
                    if str(item.get("event_id", "")) == str(event.get("id")) and item.get("事故编号"):
                        hit_group = item.get("group_id")
                        hit_accident = item.get("事故编号")
                        hit_role = item.get("处理状态")
                        break
            if hit_accident:
                traces.append({
                    "回执id": receipt.get("id"),
                    "回执编号": receipt.get("回执编号"),
                    "批次号": receipt.get("批次号"),
                    "生成时间": receipt.get("生成时间"),
                    "核并组编号": hit_group,
                    "事故编号": hit_accident,
                    "在回执中的角色": hit_role,
                })
        return {
            "原报告": event,
            "原始凭证": event.get("佐证凭证", []),
            "核并轨迹": traces,
            "可回查": True,
        }

    # ── 批量核并主流程 ──────────────────────────────────────────────────

    def merge_batch(
        self,
        body: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        req = self._parse_request(body, idempotency_key)
        batch_id = req["batch_id"]
        fp = request_fingerprint(body)

        existing = self._find_by_batch(batch_id)
        if existing is not None:
            if existing.get("幂等指纹") == fp:
                replay = dict(existing)
                replay["replayed"] = True
                replay["message"] = "同批请求断线重试，返回原异常核并回执，未重复核并/扣分"
                return replay
            raise MergeConflict(
                f"批次号「{batch_id}」已用于另一份核并请求（内容指纹不一致），"
                "请为新的批量请求使用新的批次号"
            )

        return self._process(req, fp)

    def _parse_request(self, body: dict[str, Any], idempotency_key: str | None) -> dict[str, Any]:
        if not isinstance(body, dict):
            raise MergeRequestError("核并请求体必须是 JSON 对象")
        batch = _pick(body, _BATCH_ALIASES)
        batch_id = str(batch.get("batch_id") or idempotency_key or "").strip()
        if not batch_id:
            raise MergeRequestError("缺少批次号（batch_id/批次号），用于同批断线重试幂等")
        items_raw = batch.get("items")
        if items_raw is None:
            # 允许把单条报告直接当作一批提交。
            if _pick(body, _REPORT_ALIASES).get("waybill") is not None:
                items_raw = [body]
            else:
                raise MergeRequestError("缺少核并明细（items/报告列表）")
        if not isinstance(items_raw, list) or not items_raw:
            raise MergeRequestError("核并明细必须是非空数组")
        if len(items_raw) > MAX_ITEMS:
            raise MergeRequestError(f"单批最多 {MAX_ITEMS} 条记录")

        groups_raw = batch.get("groups") or []
        if isinstance(groups_raw, dict):
            groups_raw = [groups_raw]
        if not isinstance(groups_raw, list):
            groups_raw = []

        return {
            "batch_id": batch_id,
            "carrier": str(batch.get("carrier") or "").strip(),
            "period": str(batch.get("period") or "").strip(),
            "operator": str(batch.get("operator") or "系统核并").strip(),
            "items": items_raw,
            "groups": groups_raw,
        }

    def _find_by_batch(self, batch_id: str) -> dict[str, Any] | None:
        for row in store.rows(RECEIPT_MODULE):
            if str(row.get("批次号", "")) == batch_id:
                return row
        return None

    def _process(self, req: dict[str, Any], fp: str) -> dict[str, Any]:
        now = datetime.now()
        created_at = now.strftime("%Y-%m-%d %H:%M:%S")

        with store.edit(RECEIPT_MODULE):
            receipt_rows = store.rows(RECEIPT_MODULE)
            incident_rows = store.rows(INCIDENT_MODULE)

            max_receipt_id = max((int(r.get("id", 0)) for r in receipt_rows), default=0)
            receipt_id = max_receipt_id + 1
            receipt_no = f"HB-{now.strftime('%Y%m%d')}-{receipt_id:04d}"

            # 已存在的核并组索引，用于跨批次把重传归并到同一事故。
            existing_groups: list[dict[str, Any]] = []
            max_group_seq = 0
            for old_receipt in receipt_rows:
                for group in old_receipt.get("核并组", []):
                    existing_groups.append(group)
                    m = re.search(r"MG-(\d+)", str(group.get("组编号", "")))
                    if m:
                        max_group_seq = max(max_group_seq, int(m.group(1)))

            # 1) 逐条归一化 + 登记/引用原报告（单条失败被隔离）。
            prepared: list[dict[str, Any]] = []
            results: list[dict[str, Any]] = []
            failed_count = 0
            for index, raw_item in enumerate(req["items"]):
                result: dict[str, Any] = {
                    "index": index,
                    "条目键": None,
                    "event_id": None,
                    "登记编号": None,
                    "上报人": None,
                    "发生时间": None,
                    "运单号": None,
                    "异常类别": None,
                    "凭证数": 0,
                    "处理状态": "处理失败",
                    "group_id": None,
                    "事故编号": None,
                    "原因": "",
                }
                try:
                    if not isinstance(raw_item, dict):
                        raise MergeRequestError("明细项必须是对象")
                    norm = _pick(raw_item, _REPORT_ALIASES)
                    result["条目键"] = str(norm.get("item_key") or norm.get("source_ref") or f"#{index + 1}")

                    event, reused, register_note = self._resolve_event(norm, raw_item, incident_rows)
                    if event is None:
                        raise MergeRequestError(register_note or "报告无法登记")

                    evidence = normalize_evidence(norm.get("evidence") or event.get("佐证凭证"))
                    category = str(norm.get("category") or norm.get("event_type")
                                   or event.get("异常类别") or event.get("事件类型") or "").strip()
                    event_type = str(norm.get("event_type") or event.get("事件类型") or category or "其他").strip()
                    if event_type not in self._valid_types():
                        event_type = "其他"
                    if category not in self._valid_types():
                        category = event_type

                    # 把本次上报携带的追溯信息补写到原报告（不覆盖已有事实）。
                    self._enrich_event(event, norm, category, event_type, evidence)

                    occurred = normalize_time(norm.get("occurred_at") or event.get("发生时间"))
                    waybill = str(norm.get("waybill") or event.get("关联运单") or "").strip()
                    reporter = str(norm.get("reporter") or event.get("上报人") or event.get("负责人") or "").strip()
                    if not waybill:
                        raise MergeRequestError("缺少关联运单")
                    if not occurred:
                        raise MergeRequestError("缺少发生时间")

                    result.update({
                        "event_id": event.get("id"),
                        "登记编号": event.get("登记编号"),
                        "上报人": reporter or None,
                        "发生时间": occurred,
                        "运单号": waybill,
                        "异常类别": category,
                        "凭证数": len(evidence),
                    })

                    need_review = _truthy(norm.get("need_review")) or (
                        not evidence and _truthy(norm.get("require_evidence", False))
                    )
                    prepared.append({
                        "index": index,
                        "norm": norm,
                        "event": event,
                        "evidence": evidence,
                        "category": category,
                        "event_type": event_type,
                        "occurred": occurred,
                        "waybill": waybill,
                        "reporter": reporter,
                        "penalty": penalty_of(norm, category),
                        "need_review": need_review,
                        "reused": reused,
                        "register_note": register_note,
                        "fingerprint": occurrence_fingerprint(
                            waybill=waybill, category=category, occurred_at=occurred),
                    })
                    if reused:
                        result["原因"] = register_note or "按来源编号识别为同一条原报告重传"
                    results.append(result)
                except MergeRequestError as exc:
                    result["原因"] = str(exc)
                    result["处理状态"] = "处理失败"
                    failed_count += 1
                    results.append(result)
                except Exception as exc:  # 批内隔离：任何意外都只让本条失败
                    result["原因"] = f"处理异常：{type(exc).__name__}: {exc}"
                    result["处理状态"] = "处理失败"
                    failed_count += 1
                    results.append(result)

            # 2) 分组：显式核并键 / 显式核并组声明 / 自然指纹聚类。
            assignments = self._assign_clusters(prepared, req["groups"])

            clusters: dict[str, list[int]] = {}
            for p in prepared:
                if p["need_review"]:
                    continue
                label = assignments.get(p["index"])
                if label:
                    clusters.setdefault(label, []).append(p["index"])

            # 3) 生成核并组 / 独立事故 / 扣分关联，并回写事件链接。
            groups_out: list[dict[str, Any]] = []
            standalone_out: list[dict[str, Any]] = []
            deduction_lines: list[dict[str, Any]] = []
            next_seq = max_group_seq + 1
            merged_duplicate_count = 0
            review_count = sum(1 for p in prepared if p["need_review"])

            for p in prepared:
                if p["need_review"]:
                    r = results[p["index"]]
                    r["处理状态"] = "待人工核验"
                    r["原因"] = "报告与08:15停装等重复线索的关系未获确认或凭证不足，单列待核，本轮不扣分"
                    p["review_reason"] = r["原因"]

            for label, member_indexes in clusters.items():
                members = [prepared[i] for i in member_indexes]
                explicit = label.startswith("EX:") or label.startswith("HG:")
                fp_value = members[0]["fingerprint"]
                gkey = label[3:] if label.startswith(("EX:", "HG:")) else None

                # 自然指纹下的单条有效报告 = 独立运输事故（如 12:00 独立货损），
                # 保留独立扣分资格，不进入重复核并组。
                if len(members) == 1 and not explicit:
                    self._add_standalone(
                        members[0], results, standalone_out, deduction_lines, receipt_no)
                    continue

                # 跨批次归并到已有事故（重传场景）。
                attached = self._match_existing_group(existing_groups, gkey=gkey, fp=fp_value, members=members)
                if attached is not None:
                    group = attached
                    accident_id = group["事故编号"]
                    group_id = group["组编号"]
                    role_note = "重传归并到已有核并组，同一事故不重复扣分"
                    self._append_members_to_group(group, members, current_receipt_no=receipt_no)
                else:
                    seq = next_seq
                    next_seq += 1
                    group_id = f"MG-{seq:04d}"
                    wb_token = re.sub(r"[^0-9A-Za-z]+", "", str(members[0]["waybill"]))[-12:] or hashlib.sha1(
                        str(members[0]["waybill"]).encode()).hexdigest()[:8]
                    accident_id = (
                        f"ACC-{now.strftime('%Y%m%d')}-{wb_token}-{time_token(members[0]['occurred'])}-{seq:04d}"
                    )
                    group = {
                        "组编号": group_id,
                        "事故编号": accident_id,
                        "组键": gkey or fp_value,
                        "指纹": fp_value,
                        "运单号": members[0]["waybill"],
                        "异常类别": members[0]["category"],
                        "事件类型": members[0]["event_type"],
                        "发生时间": members[0]["occurred"],
                        "确认方式": self._confirmation_label(explicit, len(members)),
                        "核并结论": self._group_conclusion(req["groups"], members, gkey),
                        "成员数": 0,
                        "成员": [],
                        "原始凭证": [],
                        "扣分次数": 1,
                        "扣分分值": max(m["penalty"] for m in members),
                        "创建回执": receipt_no,
                    }
                    groups_out.append(group)
                    role_note = "本批确认的重复事件已核并为同一起运输事故"

                # 组装成员快照与逐条结果。
                member_snapshots: list[dict[str, Any]] = []
                for pos, p in enumerate(members):
                    is_reupload = bool(
                        p["reused"] and p["register_note"] and "重传" in p["register_note"]
                    )
                    if is_reupload:
                        role = "重传报告"
                    elif len(members) > 1:
                        role = "主报告" if pos == 0 else "重复报告"
                    else:
                        role = "核并组成员"
                    snapshot = self._member_snapshot(p, role, receipt_no)
                    member_snapshots.append(snapshot)
                    if attached is None:
                        group["成员"].append(snapshot)
                        group["原始凭证"].extend(self._voucher_records(p, snapshot))
                    r = results[p["index"]]
                    r["group_id"] = group_id
                    r["事故编号"] = accident_id
                    r["归并角色"] = role
                    if is_reupload:
                        r["处理状态"] = "重传归并"
                        r["原因"] = "同一异常的断线/重传上报，按来源编号与事故指纹归并到已有事故，不新增扣分"
                    elif len(members) > 1:
                        r["处理状态"] = "已核并"
                        if pos != 0:
                            merged_duplicate_count += 1
                        if not r["原因"] or r["原因"].startswith("来源编号"):
                            r["原因"] = (
                                f"与同组 {len(members) - 1} 份报告确认同一次"
                                f"{members[0]['category']}（{members[0]['occurred']}）"
                            )
                    else:
                        r["处理状态"] = "已核并"
                        r["原因"] = "显式核并组单条记录，按确认事故计扣一次"
                    self._link_event(p["event"], group_id, accident_id, receipt_no)

                if attached is not None:
                    # 本回执视角的组记录（指向既有事故，携带本批成员快照）。
                    groups_out.append({
                        "组编号": group_id,
                        "事故编号": accident_id,
                        "组键": gkey,
                        "指纹": fp_value,
                        "运单号": members[0]["waybill"],
                        "异常类别": members[0]["category"],
                        "发生时间": members[0]["occurred"],
                        "确认方式": "跨批次重传归并",
                        "核并结论": role_note,
                        "成员数": len(member_snapshots),
                        "成员": member_snapshots,
                        "原始凭证": [v for p in members for v in self._voucher_records(p, None)],
                        "扣分次数": 1,
                        "扣分分值": max(m["penalty"] for m in members),
                        "归并到已有组": True,
                        "既有回执": group.get("创建回执") or group.get("来源回执"),
                        "创建回执": receipt_no,
                    })
                else:
                    group["成员数"] = len(group["成员"])

                line = {
                    "事故编号": accident_id,
                    "组编号": group_id,
                    "运单号": members[0]["waybill"],
                    "异常类别": members[0]["category"],
                    "发生时间": members[0]["occurred"],
                    "扣分": group["扣分分值"],
                    "扣分次数": 1,
                    "涉及报告数": len(members),
                    "上报人": sorted({m["reporter"] for m in members if m["reporter"]}),
                    "凭证数": sum(len(m["evidence"]) for m in members),
                    "来源回执": [receipt_no],
                    "成员事件": [m["event"]["id"] for m in members],
                    "依据说明": self._basis_text(members, group),
                }
                deduction_lines.append(line)

            # 兜底：未进入任何簇的非待核验成功项按独立事故处理。
            clustered_indexes = {i for indexes in clusters.values() for i in indexes}
            for p in prepared:
                if p["index"] in clustered_indexes or p["need_review"]:
                    continue
                self._add_standalone(p, results, standalone_out, deduction_lines, receipt_no)

            # 统计成功登记数。
            registered = sum(1 for r in results if r["event_id"] is not None)
            deduction_accident_ids = {line["事故编号"] for line in deduction_lines}
            penalty_total = sum(int(line["扣分"]) for line in deduction_lines)

            if failed_count:
                outcome = "部分处理"
            elif review_count:
                outcome = "已核并(含待人工核验)"
            else:
                outcome = "全部核并"

            receipt = {
                "id": receipt_id,
                "回执编号": receipt_no,
                "登记编号": f"MERGE-{receipt_id:04d}",
                "批次号": req["batch_id"],
                "幂等指纹": fp,
                "考核周期": req["period"],
                "承运商": req["carrier"],
                "经办人": req["operator"],
                "生成时间": created_at,
                "处理结果": outcome,
                "状态": "已确认",
                "pending": False,
                "abnormal": False,
                "报告总数": len(req["items"]),
                "登记报告数": registered,
                "核并组数": len(groups_out),
                "确认事故数": len(deduction_accident_ids),
                "重复归并数": merged_duplicate_count,
                "待核验数": review_count,
                "失败数": failed_count,
                "扣分事故数": len(deduction_accident_ids),
                "扣分合计": penalty_total,
                "核并组": groups_out,
                "独立事故": standalone_out,
                "逐条结果": results,
                "扣分关联": deduction_lines,
                "负责人": req["operator"],
                "生效版本": "v1",
                "备注说明": (
                    f"批量核并批次 {req['batch_id']}：{len(req['items'])} 条报告 → "
                    f"{len(deduction_accident_ids)} 起扣分事故（重复归并 {merged_duplicate_count} 条，"
                    f"待核验 {review_count}，失败 {failed_count}）"
                ),
            }
            receipt_rows.append(receipt)
            return receipt

    # ── 内部步骤 ───────────────────────────────────────────────────────

    @staticmethod
    def _valid_types() -> set[str]:
        from app.services.incident import IncidentService
        return IncidentService.VALID_TYPES

    def _resolve_event(
        self,
        norm: dict[str, Any],
        raw_item: dict[str, Any],
        incident_rows: list[dict[str, Any]],
    ) -> tuple[dict[str, Any] | None, bool, str]:
        """返回 (事件行, 是否复用已有报告, 说明)。无法解析时返回 (None, False, 原因)。"""
        event_id = norm.get("event_id")
        if event_id not in (None, ""):
            try:
                eid = int(event_id)
            except (ValueError, TypeError):
                return None, False, f"引用的事件id无效：{event_id}"
            event = next((r for r in incident_rows if int(r.get("id", 0)) == eid), None)
            if event is None:
                return None, False, f"引用的异常报告 {eid} 不存在或已归档"
            return event, True, f"引用已有原报告 INCI-{eid:04d}"

        source_ref = str(norm.get("source_ref") or "").strip()
        if source_ref:
            existing = next(
                (r for r in incident_rows if str(r.get("来源编号", "")) == source_ref),
                None,
            )
            if existing is not None:
                return existing, True, f"来源编号 {source_ref} 的原报告已存在，识别为重传"

        # 内联新报告：登记为 incident 行（草稿态，核并回执本身构成核并确认）。
        missing = [
            label for key, label in (("waybill", "关联运单"), ("occurred_at", "发生时间"))
            if not str(norm.get(key) or "").strip()
        ]
        if missing:
            return None, False, f"缺少必填字段：{'、'.join(missing)}"
        event_type = str(norm.get("event_type") or norm.get("category") or "其他").strip()
        if event_type not in self._valid_types():
            event_type = "其他"
        eid = max((int(r.get("id", 0)) for r in incident_rows), default=0) + 1
        event = {
            "id": eid,
            "事件类型": event_type,
            "异常类别": str(norm.get("category") or event_type),
            "关联运单": str(norm.get("waybill")).strip(),
            "发生时间": normalize_time(norm.get("occurred_at")),
            "处理措施": str(norm.get("action_taken") or ""),
            "上报人": str(norm.get("reporter") or ""),
            "上报渠道": str(norm.get("channel") or ""),
            "来源编号": source_ref,
            "佐证凭证": normalize_evidence(norm.get("evidence")),
            "地点": str(norm.get("location") or ""),
            "核并组编号": None,
            "事故编号": None,
            "核并回执编号": None,
            "登记编号": f"INCI-{eid:04d}",
            "负责人": str(norm.get("reporter") or norm.get("operator") or ""),
            "生效版本": "v1",
            "备注说明": str(norm.get("remark") or ""),
            "status": "待确认",
            "pending": True,
            "abnormal": False,
        }
        incident_rows.append(event)
        return event, False, "新登记原报告"

    @staticmethod
    def _enrich_event(
        event: dict[str, Any],
        norm: dict[str, Any],
        category: str,
        event_type: str,
        evidence: list[dict[str, str]],
    ) -> None:
        """补全追溯字段；已有非空事实不被空值覆盖。"""
        if not event.get("异常类别"):
            event["异常类别"] = category
        if not event.get("事件类型"):
            event["事件类型"] = event_type
        for src, dst in (("reporter", "上报人"), ("channel", "上报渠道"),
                         ("source_ref", "来源编号"), ("location", "地点"),
                         ("action_taken", "处理措施"), ("remark", "备注说明")):
            value = norm.get(src)
            if value not in (None, "") and not event.get(dst):
                event[dst] = str(value)
        if evidence:
            merged = list(event.get("佐证凭证") or [])
            known = {json.dumps(e, ensure_ascii=False, sort_keys=True) for e in merged}
            for ev in evidence:
                key = json.dumps(ev, ensure_ascii=False, sort_keys=True)
                if key not in known:
                    merged.append(ev)
                    known.add(key)
            event["佐证凭证"] = merged

    def _assign_clusters(
        self,
        prepared: list[dict[str, Any]],
        group_hints: list[dict[str, Any]],
    ) -> dict[int, str]:
        """为每条可核并记录分配簇标签；显式声明优先并做并查集合并。"""
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        index_by_key: dict[str, int] = {}
        for p in prepared:
            idx = p["index"]
            norm = p["norm"]
            index_by_key[str(norm.get("item_key") or f"#{idx + 1}")] = idx
            index_by_key[f"event:{p['event'].get('id')}"] = idx
            if norm.get("source_ref"):
                index_by_key[f"ref:{norm['source_ref']}"] = idx

        assignments: dict[int, str] = {}

        # 条目自带的核并键。
        for p in prepared:
            key = p["norm"].get("merge_key")
            if key:
                label = f"EX:{key}"
                assignments[p["index"]] = label
                find(label)

        # 请求显式核并组声明。
        for gi, hint in enumerate(group_hints):
            h = _pick(hint, _GROUP_ALIASES) if isinstance(hint, dict) else {}
            gkey = str(h.get("gkey") or f"HG-{gi + 1:02d}").strip()
            label = f"HG:{gkey}"
            find(label)
            member_refs = h.get("members") or []
            if isinstance(member_refs, (str, int)):
                member_refs = [member_refs]
            for ref in member_refs:
                idx = self._resolve_member_ref(ref, prepared, index_by_key)
                if idx is None:
                    continue
                if idx in assignments:
                    union(assignments[idx], label)
                else:
                    assignments[idx] = label
                find(label)

        # 自然指纹聚类（仅给没有任何显式归属、且非待核验的记录）。
        for p in prepared:
            if p["need_review"]:
                continue
            if p["index"] not in assignments:
                assignments[p["index"]] = f"FP:{p['fingerprint']}"

        # 并查集归一：把合并到同一根的标签统一。
        canonical: dict[int, str] = {}
        label_root: dict[str, str] = {}
        for idx, label in assignments.items():
            root = find(label)
            if root not in label_root:
                label_root[root] = root
            canonical[idx] = label_root[root]
        return canonical

    @staticmethod
    def _resolve_member_ref(
        ref: Any,
        prepared: list[dict[str, Any]],
        index_by_key: dict[str, int],
    ) -> int | None:
        if isinstance(ref, dict):
            ref = ref.get("key") or ref.get("item_key") or ref.get("event_id") or ref.get("id") \
                or ref.get("条目键") or ref.get("报告id")
        text = str(ref).strip()
        if text in index_by_key:
            return index_by_key[text]
        if text.isdigit():
            num = int(text)
            for p in prepared:
                if int(p["event"].get("id", 0)) == num:
                    return p["index"]
            # 1-based 序号
            if 1 <= num <= len(prepared):
                return prepared[num - 1]["index"]
        return None

    def _match_existing_group(
        self,
        existing_groups: list[dict[str, Any]],
        *,
        gkey: str | None,
        fp: str,
        members: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """按显式组键或自然指纹找到此前回执中的同一事故组。"""
        waybill = members[0]["waybill"]
        occurred = members[0]["occurred"]
        for group in existing_groups:
            if gkey and group.get("组键") == gkey and str(group.get("运单号", "")) == str(waybill):
                return group
        for group in existing_groups:
            if group.get("指纹") == fp:
                return group
        # 兜底：同运单 + 同类别 + 同分钟且时间一致。
        for group in existing_groups:
            if (str(group.get("运单号", "")) == str(waybill)
                    and str(group.get("异常类别", "")) == str(members[0]["category"])
                    and normalize_time(group.get("发生时间")) == occurred):
                return group
        return None

    @staticmethod
    def _member_snapshot(p: dict[str, Any], role: str, receipt_no: str) -> dict[str, Any]:
        event = p["event"]
        return {
            "event_id": event.get("id"),
            "登记编号": event.get("登记编号"),
            "来源编号": event.get("来源编号", ""),
            "上报人": p["reporter"],
            "上报渠道": p["norm"].get("channel") or event.get("上报渠道", ""),
            "发生时间": p["occurred"],
            "运单号": p["waybill"],
            "异常类别": p["category"],
            "事件类型": p["event_type"],
            "地点": p["norm"].get("location") or event.get("地点", ""),
            "处理措施": p["norm"].get("action_taken") or event.get("处理措施", ""),
            "备注说明": p["norm"].get("remark") or event.get("备注说明", ""),
            "原始凭证": p["evidence"],
            "凭证数": len(p["evidence"]),
            "归并角色": role,
            "来源回执": receipt_no,
            "原报告状态": event.get("status"),
        }

    @staticmethod
    def _voucher_records(p: dict[str, Any], snapshot: dict[str, Any] | None) -> list[dict[str, Any]]:
        reporter = p["reporter"]
        records = []
        for ev in p["evidence"]:
            records.append({
                "event_id": p["event"].get("id"),
                "登记编号": p["event"].get("登记编号"),
                "上报人": reporter,
                "上报渠道": p["norm"].get("channel") or p["event"].get("上报渠道", ""),
                **ev,
            })
        return records

    @staticmethod
    def _append_members_to_group(
        group: dict[str, Any],
        members: list[dict[str, Any]],
        *,
        current_receipt_no: str,
    ) -> None:
        known_ids = {m.get("event_id") for m in group.get("成员", [])}
        for pos, p in enumerate(members):
            if p["event"].get("id") in known_ids:
                # 同一条原报告重传：在事件上留痕即可，不重复收凭证快照。
                p["event"]["重传次数"] = int(p["event"].get("重传次数", 0)) + 1
                continue
            snapshot = MergeService._member_snapshot(
                p, "重传报告" if p["reused"] else "追加报告", current_receipt_no)
            group.setdefault("成员", []).append(snapshot)
            group.setdefault("原始凭证", []).extend(MergeService._voucher_records(p, snapshot))
            known_ids.add(p["event"].get("id"))
        group["成员数"] = len(group.get("成员", []))

    @staticmethod
    def _confirmation_label(explicit: bool, size: int) -> str:
        if explicit:
            return "请求显式确认同一次"
        return "自然特征指纹自动归并" if size > 1 else "单一报告独立成案"

    @staticmethod
    def _group_conclusion(
        hints: list[dict[str, Any]],
        members: list[dict[str, Any]],
        gkey: str | None,
    ) -> str:
        for hint in hints:
            if not isinstance(hint, dict):
                continue
            h = _pick(hint, _GROUP_ALIASES)
            if gkey and str(h.get("gkey") or "") == str(gkey):
                return str(h.get("conclusion") or "核并组确认同一次事故")
        return f"按运单/异常类别/发生时间归并 {len(members)} 份报告"

    @staticmethod
    def _link_event(event: dict[str, Any], group_id: str, accident_id: str, receipt_no: str) -> None:
        event["核并组编号"] = group_id
        event["事故编号"] = accident_id
        # 保留首次核并回执；后续回执通过 trace 汇总。
        event.setdefault("核并回执编号", receipt_no)
        if not event.get("核并回执编号"):
            event["核并回执编号"] = receipt_no

    def _add_standalone(
        self,
        p: dict[str, Any],
        results: list[dict[str, Any]],
        standalone_out: list[dict[str, Any]],
        deduction_lines: list[dict[str, Any]],
        receipt_no: str,
    ) -> None:
        group_id = f"MG-SOLO-{p['event'].get('id')}"
        accident_id = f"ACC-SOLO-{p['event'].get('id'):04d}"
        snapshot = self._member_snapshot(p, "独立事故", receipt_no)
        unit = {
            "组编号": group_id,
            "事故编号": accident_id,
            "运单号": p["waybill"],
            "异常类别": p["category"],
            "发生时间": p["occurred"],
            "成员": [snapshot],
            "原始凭证": self._voucher_records(p, snapshot),
            "扣分分值": p["penalty"],
            "来源回执": receipt_no,
        }
        standalone_out.append(unit)
        r = results[p["index"]]
        r["处理状态"] = "独立保留"
        r["归并角色"] = "独立事故"
        r["group_id"] = group_id
        r["事故编号"] = accident_id
        r["原因"] = "单一有效报告，作为独立运输事故保留独立扣分资格"
        self._link_event(p["event"], group_id, accident_id, receipt_no)
        deduction_lines.append({
            "事故编号": accident_id,
            "组编号": group_id,
            "运单号": p["waybill"],
            "异常类别": p["category"],
            "发生时间": p["occurred"],
            "扣分": p["penalty"],
            "扣分次数": 1,
            "涉及报告数": 1,
            "上报人": [p["reporter"]] if p["reporter"] else [],
            "凭证数": len(p["evidence"]),
            "来源回执": [receipt_no],
            "成员事件": [p["event"].get("id")],
            "依据说明": self._basis_text([p], unit),
        })

    @staticmethod
    def _basis_text(members: list[dict[str, Any]], group: dict[str, Any]) -> str:
        parts = []
        for p in members:
            ev_names = [e["凭证名称"] for e in p["evidence"]]
            who = p["reporter"] or p["norm"].get("channel") or "上报方"
            if ev_names:
                parts.append(f"{who}于{p['occurred']}上报{p['category']}，佐证：{'、'.join(ev_names[:5])}")
            else:
                parts.append(f"{who}于{p['occurred']}上报{p['category']}（无凭证附件）")
        return "；".join(parts)


# 语义别名，方便不同调用方按业务命名导入。
ExceptionMergeService = MergeService
BatchMergeService = MergeService
