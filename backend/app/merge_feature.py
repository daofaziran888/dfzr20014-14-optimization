"""异常核并与履约考核联动接口。

路径约定（同时提供业务语义别名，便于不同调用方接入）：

- ``POST /api/exception-merges``            批量核并（body 带 batch_id 幂等键）
- ``GET  /api/exception-merges``            核并回执列表
- ``GET  /api/exception-merges/trace``     按原报告逐条回查核并轨迹与凭证
- ``GET  /api/exception-merges/{ref}``      回执详情（id/回执编号/批次号）
- ``POST /api/exception-merges/report``     单条异常上报即核并（重传归并）
- ``POST /api/performance/assess``         履约考核接收核并回执并逐起关联事故
- ``POST /api/operations/merge-and-assess`` 同时发出批量核并与考核审定
- ``GET  /api/score-adjustments``          差额待办（已审定期间改分事项）
- ``POST /api/score-adjustments/{id}/review`` 采纳/驳回改分

所有写接口都以批次号/考核指纹保证断线重试幂等；批内单条失败以逐条结果返回，
不中断整批。
"""
from __future__ import annotations

import hashlib
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request

from app.services.merge import MergeConflict, MergeRequestError, MergeService
from app.services.performance import PerformanceService
from app.services.adjustment import ScoreAdjustmentService

router = APIRouter(prefix="/api", tags=["异常核并与考核联动"])

merge_svc = MergeService()
performance_svc = PerformanceService()
adjustment_svc = ScoreAdjustmentService()


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"请求体必须是合法 JSON 对象：{exc}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


def _first(body: dict[str, Any], keys: list[str], default: Any = None) -> Any:
    for key in keys:
        if key in body and body[key] not in (None, ""):
            return body[key]
    return default


def _merge_response(receipt: dict[str, Any]) -> dict[str, Any]:
    replayed = bool(receipt.get("replayed"))
    return {
        "ok": True,
        "replayed": replayed,
        "message": receipt.get(
            "message",
            "同批请求重试，返回原异常核并回执" if replayed else "批量核并完成，异常核并回执已生成",
        ),
        "receipt": receipt,
        # 平铺关键字段，方便调用方直接按业务字段读取。
        "回执编号": receipt.get("回执编号"),
        "批次号": receipt.get("批次号"),
        "处理结果": receipt.get("处理结果"),
        "核并组": receipt.get("核并组", []),
        "独立事故": receipt.get("独立事故", []),
        "逐条结果": receipt.get("逐条结果", []),
        "扣分关联": receipt.get("扣分关联", []),
        "扣分事故数": receipt.get("扣分事故数"),
        "失败数": receipt.get("失败数"),
        "待核验数": receipt.get("待核验数"),
    }


# ── 批量核并 ────────────────────────────────────────────────────────────────

@router.post("/exception-merges", summary="批量核并异常事件并生成核并回执", operation_id="create_exception_merge")
@router.post("/exception-merge/batch", summary="批量核并（别名路径）", operation_id="create_exception_merge_alias_1")
@router.post("/exception/merge", summary="批量核并（别名路径）", operation_id="create_exception_merge_alias_2")
@router.post("/merge-batch", summary="批量核并（别名路径）", operation_id="create_merge_batch_alias_3")
@router.post("/merge/batch", summary="批量核并（别名路径）", operation_id="create_merge_batch_alias_4")
@router.post("/batch-merges", summary="批量核并（别名路径）", operation_id="create_batch_merges_alias_5")
@router.post("/incident/batch-merge", summary="异常事件批量核并（别名路径）", operation_id="create_incident_batch_merge_alias_6")
@router.post("/incidents/batch-merge", summary="异常事件批量核并（别名路径）", operation_id="create_incidents_batch_merge_alias_7")
async def create_merge(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    body = await _json_body(request)
    try:
        receipt = merge_svc.merge_batch(body, idempotency_key=idempotency_key)
    except MergeRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except MergeConflict as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    return _merge_response(receipt)


@router.post("/exception-merges/report", summary="单条异常上报并自动核并（含仓库重传）", operation_id="ingest_single_exception_report")
async def ingest_single_report(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    body = await _json_body(request)
    # 单条上报包装成只有一个明细的批次；未显式给批次号时按来源/指纹生成确定性幂等键。
    if any(key in body for key in ("items", "reports", "records", "明细", "报告列表")):
        batch = body
    else:
        source_ref = _first(body, ["来源编号", "source_ref", "上报编号", "外部编号"])
        waybill = _first(body, ["关联运单", "运单号", "waybill"])
        occurred = _first(body, ["发生时间", "occurred_at", "时间"])
        category = _first(body, ["异常类别", "事件类型", "category", "type"])
        deterministic = f"SINGLE::{source_ref or ''}|{waybill or ''}|{category or ''}|{occurred or ''}"
        digest = hashlib.sha1(deterministic.encode("utf-8")).hexdigest()[:10]
        batch_id = _first(body, ["batch_id", "批次号", "request_id"]) or f"SINGLE-{digest}"
        batch = {
            "batch_id": batch_id,
            "承运商": _first(body, ["承运商", "carrier"]),
            "考核周期": _first(body, ["考核周期", "period"]),
            "经办人": _first(body, ["经办人", "负责人", "operator"]),
            "items": [body],
        }
    try:
        receipt = merge_svc.merge_batch(batch, idempotency_key=idempotency_key)
    except MergeRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except MergeConflict as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    return _merge_response(receipt)


@router.get("/exception-merges", summary="异常核并回执列表", operation_id="list_exception_merges")
@router.get("/merge-receipts", summary="异常核并回执列表（别名路径）", operation_id="list_merge_receipts_alias")
def list_merges(
    carrier: str | None = Query(default=None),
    period: str | None = Query(default=None),
    batch_id: str | None = Query(default=None),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    items, total = merge_svc.list_receipts(
        carrier=carrier, period=period, batch_id=batch_id,
        keyword=keyword, page=page, size=size,
    )
    return {"items": items, "total": total, "page": page, "size": size}


@router.get("/exception-merges/trace", summary="按原报告回查核并轨迹、上报人与原始凭证", operation_id="trace_exception_event")
@router.get("/exception-trace", summary="原报告核并追溯（别名路径）", operation_id="exception_trace_alias")
def trace_event(
    event_id: int | None = Query(default=None),
    report_no: str | None = Query(default=None),
) -> dict[str, Any]:
    ref: Any = event_id if event_id is not None else report_no
    if ref is None:
        raise HTTPException(status_code=422, detail="必须提供 event_id 或 report_no")
    traced = merge_svc.trace_event(ref)
    if traced is None:
        raise HTTPException(status_code=404, detail=f"原报告 {ref} 不存在")
    return {"ok": True, **traced}


@router.get("/exception-merges/{receipt_ref}", summary="异常核并回执详情", operation_id="get_exception_merge")
@router.get("/merge-receipts/{receipt_ref}", summary="异常核并回执详情（别名路径）", operation_id="get_merge_receipt_alias")
def get_merge(receipt_ref: str) -> dict[str, Any]:
    receipt = merge_svc.get_receipt(receipt_ref)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"异常核并回执 {receipt_ref} 不存在")
    return {"ok": True, "receipt": receipt, **receipt}


# ── 履约考核接收核并回执 ───────────────────────────────────────────────────

def _extract_receipt_refs(body: dict[str, Any]) -> list[Any]:
    refs: list[Any] = []
    for key in ("receipts", "receipt_refs", "receipt_ids", "receipt_id", "回执", "核并回执",
                "核并回执编号", "回执编号", "merge_receipts", "merge_receipt_ids", "receipt"):
        if key not in body or body[key] in (None, "", []):
            continue
        value = body[key]
        if isinstance(value, (list, tuple)):
            refs.extend(value)
        else:
            refs.append(value)
    # 整个请求体本身就是一份回执（含回执编号与核并组）。
    if not refs and body.get("核并组"):
        refs.append(body)
    return refs


@router.post("/performance/assess", summary="履约考核接收异常核并回执并逐起关联事故", operation_id="assess_performance_with_receipts")
@router.post("/performance/review-merge", summary="考核核并审定（别名路径）", operation_id="assess_performance_alias_1")
@router.post("/performance/merge-assessment", summary="考核核并审定（别名路径）", operation_id="assess_performance_alias_2")
async def assess_performance(request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    carrier = _first(body, ["承运商", "承运商名称", "carrier", "carrier_name"])
    period = _first(body, ["考核周期", "周期", "period"])
    refs = _extract_receipt_refs(body)
    auto_approve = _first(body, ["auto_approve", "自动审定", "审定", "approve"], True)
    operator = _first(body, ["经办人", "负责人", "operator", "审定人"], "系统考核")
    request_id = _first(body, ["request_id", "请求编号", "幂等键"])
    try:
        result = performance_svc.assess_from_receipts(
            str(carrier or ""), str(period or ""), refs,
            auto_approve=bool(auto_approve), operator=str(operator),
            request_id=str(request_id) if request_id else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return result


# ── 一体化：同时发出批量核并 + 考核审定 ────────────────────────────────────

@router.post("/operations/merge-and-assess", summary="同时发出批量核并和考核审定", operation_id="merge_and_assess")
@router.post("/merge-and-assess", summary="批量核并并考核审定（别名路径）", operation_id="merge_and_assess_alias")
async def merge_and_assess(
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    body = await _json_body(request)
    merge_body = body.get("merge") or body.get("核并请求") or body.get("batch")
    if not isinstance(merge_body, dict):
        merge_body = body

    try:
        receipt = merge_svc.merge_batch(merge_body, idempotency_key=idempotency_key)
    except MergeRequestError as exc:
        raise HTTPException(status_code=422, detail=f"核并请求无效：{exc}")
    except MergeConflict as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))

    carrier = _first(body, ["承运商", "carrier"]) or receipt.get("承运商")
    period = _first(body, ["考核周期", "period"]) or receipt.get("考核周期")
    auto_approve = _first(body, ["auto_approve", "自动审定", "同时审定"], True)
    operator = _first(body, ["经办人", "负责人", "operator"], "系统")
    request_id = _first(body, ["request_id", "请求编号"]) or receipt.get("批次号")

    if not carrier or not period:
        return {
            "ok": True,
            "message": "核并已完成；请求未指定承运商/考核周期，未触发考核审定",
            "receipt": _merge_response(receipt),
            "assessment": None,
            "adjustment": None,
        }

    try:
        assessment_result = performance_svc.assess_from_receipts(
            str(carrier), str(period), [receipt.get("id")],
            auto_approve=bool(auto_approve), operator=str(operator),
            request_id=str(request_id) if request_id else None,
        )
    except (ValueError, LookupError) as exc:
        return {
            "ok": False,
            "message": f"核并回执已生成，但考核审定失败：{exc}",
            "receipt": _merge_response(receipt),
            "assessment": None,
            "adjustment": None,
        }

    return {
        "ok": True,
        "message": assessment_result["mode"],
        "receipt": _merge_response(receipt),
        "assessment": assessment_result["assessment"],
        "adjustment": assessment_result.get("adjustment"),
        "deduction_lines": assessment_result["deduction_lines"],
        "summary": {
            "承运商": carrier,
            "考核周期": period,
            "评分": assessment_result["score"],
            "运力评分": assessment_result["rating_score"],
            "扣分合计": assessment_result["penalty"],
            "扣分事故数": assessment_result["accident_count"],
            "奖惩建议": assessment_result["reward"],
            "考核模式": assessment_result["mode"],
            "差额待办": (assessment_result.get("adjustment") or {}).get("改分编号"),
        },
    }


# ── 差额待办（已审定期间改分事项） ─────────────────────────────────────────

@router.get("/score-adjustments", summary="差额待办列表（已审定期间留待复核的改分事项）", operation_id="list_score_adjustments")
@router.get("/adjustments", summary="差额待办列表（别名路径）", operation_id="list_adjustments_alias")
def list_adjustments(
    carrier: str | None = Query(default=None),
    period: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    rows = store_rows("score_adjustment", carrier, period, status)
    rows.sort(key=lambda r: int(r.get("id", 0)), reverse=True)
    total = len(rows)
    page_rows = rows[(page - 1) * size: (page - 1) * size + size]
    return {"items": page_rows, "total": total, "page": page, "size": size}


def store_rows(module: str, carrier: str | None, period: str | None, status: str | None) -> list[dict[str, Any]]:
    from app.store import store
    rows = list(store.rows(module))
    if carrier:
        rows = [r for r in rows if str(r.get("承运商", "")) == carrier.strip()]
    if period:
        rows = [r for r in rows if str(r.get("考核周期", "")) == period.strip()]
    if status:
        rows = [r for r in rows if r.get("status") == status or r.get("待办状态") == status]
    return rows


@router.get("/score-adjustments/{adjustment_id}", summary="差额待办详情", operation_id="get_score_adjustment")
@router.get("/adjustments/{adjustment_id}", summary="差额待办详情（别名路径）", operation_id="get_adjustment_alias")
def get_adjustment(adjustment_id: int) -> dict[str, Any]:
    adj = adjustment_svc.get_entry(adjustment_id)
    if adj is None:
        raise HTTPException(status_code=404, detail=f"差额待办 {adjustment_id} 不存在")
    return {"ok": True, "adjustment": adj, **adj}


@router.post("/score-adjustments/{adjustment_id}/review", summary="复核差额待办：采纳改分/驳回", operation_id="review_score_adjustment")
@router.post("/adjustments/{adjustment_id}/review", summary="复核差额待办（别名路径）", operation_id="review_adjustment_alias")
async def review_adjustment(adjustment_id: int, request: Request) -> dict[str, Any]:
    body = await _json_body(request)
    decision = _first(body, ["decision", "结论", "复核结论", "action"], "")
    reviewer = _first(body, ["reviewer", "复核人", "operator"], "复核主管")
    adj, message = adjustment_svc.review(adjustment_id, str(decision), str(reviewer))
    if adj is None:
        if "不存在" in message:
            raise HTTPException(status_code=404, detail=message)
        if "已复核" in message:
            raise HTTPException(status_code=409, detail=message)
        raise HTTPException(status_code=422, detail=message)
    return {"ok": True, "message": message, "adjustment": adj}
