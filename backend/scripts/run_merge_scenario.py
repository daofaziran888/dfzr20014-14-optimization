#!/usr/bin/env python3
"""异常批量核并 + 履约考核 端到端场景核验脚本（仅用标准库）。

按业务叙事依次对运行中的服务发出请求并核对：

1. 同一运单三份 08:15 停装报告（司机/仓库/第三份待核）+ 12:00 独立货损
   + 一条批内不可处理记录 → 批量核并回执；
2. 同批请求断线重试 → 原回执幂等返回，不额外减分；
3. 仓库在考核期间重传 08:15 异常 → 归并到同一事故；
4. 同时发出批量核并与考核审定（/api/operations/merge-and-assess）；
5. 已审定周期 2026-Q3 接收同一回执 → 生成差额待办（留待复核的改分事项）；
6. 回查评分、差额待办与 12:00 独立货损的原始凭证依据。

用法：
    python backend/scripts/run_merge_scenario.py --base-url http://127.0.0.1:8000
    python backend/scripts/run_merge_scenario.py --base-url http://127.0.0.1:8019 --adopt
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _url(self, path: str) -> str:
        parts = urlsplit(self.base + path)
        if parts.query:
            query = urlencode(parse_qsl(parts.query, keep_blank_values=True))
            return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
        return self.base + path

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self._url(path), data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise SystemExit(f"请求失败 {method} {path} → HTTP {exc.code}: {detail}") from exc

    def get(self, path: str) -> dict[str, Any]:
        return self.call("GET", path)

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("POST", path, payload)


def banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


def check(name: str, condition: bool, detail: str = "") -> bool:
    mark = "✅ PASS" if condition else "❌ FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    return condition


def main() -> int:
    parser = argparse.ArgumentParser(description="异常核并与履约考核场景核验")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--tag", default=time.strftime("%m%d%H%M%S"),
                        help="批次号后缀，保证脚本可重复运行")
    parser.add_argument("--adopt", action="store_true", help="核验后采纳差额待办（默认保留待复核）")
    args = parser.parse_args()

    cli = Client(args.base_url)
    tag = args.tag
    checks: list[bool] = []

    health = cli.get("/api/health")
    print(f"健康检查：{health}")
    checks.append(check("服务健康", health.get("ok") is True))

    # 0) 准备本轮专用运单。
    wb = cli.post("/api/waybill", {"values": {
        "调度单号": f"DISP-MERGE-0815-{tag}",
        "实际装车时间": "2026-12-02 07:50",
        "预计到达": "2026-12-05 18:00",
        "备注说明": "08:15停装 + 12:00货损场景运单",
    }})
    waybill_id = str(wb["entry"]["id"])
    print(f"已登记场景运单 id={waybill_id}")

    # 1) 把 2026-Q3 的种子考核报告 PERF-0001 审定，用于演示“已审定期间改分待办”。
    approve_q3 = cli.post("/api/performance/1/actions", {"action": "审定考核"})
    q3_status = approve_q3.get("entry", {}).get("status")
    print(f"预置已审定周期 2026-Q3 / 顺达物流 PERF-0001：status={q3_status}")

    # 2) 同时发出批量核并 + 考核审定（2026-12 本轮）。
    main_batch_id = f"SCENARIO-{tag}-0815-MAIN"
    scenario = {
        "batch_id": main_batch_id,
        "承运商": "顺达物流",
        "考核周期": "2026-12",
        "经办人": "考核系统",
        "auto_approve": True,
        "核并组": [{
            "组键": "G-0815-停装",
            "结论": "司机照片/GPS轨迹与仓库监控/停装登记单互证，确认同一次08:15停装",
            "成员": ["drv-0815", "wh-0815"],
        }],
        "items": [
            {
                "key": "drv-0815",
                "事件类型": "停装", "异常类别": "停装",
                "关联运单": waybill_id, "发生时间": "2026-12-02 08:15",
                "上报人": "王师傅（司机）", "上报渠道": "司机端APP",
                "来源编号": "DRV-STOP-0815-01", "地点": "武汉阳逻仓库装车位3",
                "凭证": [
                    {"凭证类型": "现场照片", "凭证名称": "0815停装现场.jpg", "凭证编号": "PH-DRV-1"},
                    "GPS轨迹截图_0815.png",
                ],
                "备注说明": "装车流程中断，车辆等待仓库指令",
            },
            {
                "key": "wh-0815",
                "事件类型": "停装", "异常类别": "停装",
                "关联运单": waybill_id, "发生时间": "2026-12-02 08:15",
                "上报人": "李娜（武汉仓理货员）", "上报渠道": "仓库WMS",
                "来源编号": "WH-STOP-0815-02", "地点": "武汉阳逻仓库装车位3",
                "凭证": [
                    {"凭证类型": "监控截图", "凭证名称": "0815装车区监控.png", "凭证编号": "CAM-0815-3"},
                    {"凭证类型": "停装登记单", "凭证名称": "停装登记单-WB0815.pdf", "凭证编号": "STOP-REG-0815"},
                ],
                "备注说明": "仓库同步登记停装，与司机所报为同一事件",
            },
            {
                "key": "third-0815",
                "事件类型": "停装", "异常类别": "停装",
                "关联运单": waybill_id, "发生时间": "2026-12-02 08:15",
                "上报人": "客服小陈（转述货主）", "上报渠道": "客服工单",
                "来源编号": "CS-0815-03",
                "地点": "武汉阳逻仓库（描述不一致）",
                "凭证": [], "需人工核验": True,
                "备注说明": "电话转述无佐证，与已确认组关系待核",
            },
            {
                "key": "cargo-1200",
                "事件类型": "货损", "异常类别": "货损",
                "关联运单": waybill_id, "发生时间": "2026-12-02 12:00",
                "上报人": "仓库装卸组-赵强", "上报渠道": "仓库WMS",
                "来源编号": "WH-DAMAGE-1200-04",
                "凭证": [
                    {"凭证类型": "破损照片", "凭证名称": "1200货损外包装破损.jpg", "凭证编号": "DMG-PH-1"},
                    {"凭证类型": "开箱视频", "凭证名称": "1200开箱核验.mp4", "凭证编号": "DMG-VID-2"},
                    {"凭证类型": "货损单", "凭证名称": "货损确认单1200.pdf", "凭证编号": "DMG-FORM-3"},
                ],
                "confirmed": True,
                "备注说明": "中午卸货发现外包装破损，独立于上午停装",
            },
            {"key": "bad-ref", "event_id": 999999},
        ],
    }

    banner("① 同时发出批量核并与考核审定")
    orchestrated = cli.post("/api/operations/merge-and-assess", scenario)
    receipt = orchestrated["receipt"]
    main_receipt_id = receipt["receipt"]["id"]
    summary = orchestrated["summary"]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("\n逐条处理结果：")
    for item in receipt["逐条结果"]:
        print(f"  - [{item['index']}] {item['条目键']:<14} {item['处理状态']:<8} "
              f"事故={item.get('事故编号') or '-'} 原因={item['原因']}")

    checks.append(check("核并组恰为 1 个（08:15 司机+仓库）",
                       receipt["核并组"] and receipt["核并组"][0]["异常类别"] == "停装"
                       and len(receipt["核并组"][0]["成员"]) == 2))
    checks.append(check("12:00 独立货损为独立扣分事故",
                        any(l["异常类别"] == "货损" and l["发生时间"] == "2026-12-02 12:00"
                            for l in receipt["扣分关联"])))
    checks.append(check("同一确认重复组只扣一次 + 独立货损一次 = 2 起 / 6 分",
                       summary["扣分事故数"] == 2 and summary["扣分合计"] == 6
                       and summary["评分"] == round(summary["运力评分"] * 0.7 + 94 * 0.3, 1),
                       f"评分={summary['评分']} 扣分={summary['扣分合计']}"))
    checks.append(check("批内不可处理记录有单独失败结果",
                        receipt["失败数"] == 1
                        and next(r for r in receipt["逐条结果"] if r["条目键"] == "bad-ref")["处理状态"] == "处理失败"))
    checks.append(check("第三份 08:15 单列待人工核验且不扣分",
                         receipt["待核验数"] == 1
                         and next(r for r in receipt["逐条结果"] if r["条目键"] == "third-0815")["处理状态"] == "待人工核验"))
    checks.append(check("本轮考核已审定并逐起关联事故",
                        orchestrated["assessment"]["status"] == "已确认"
                        and len(orchestrated["assessment"]["扣分明细"]) == 2))

    stop_accident = receipt["核并组"][0]["事故编号"]
    damage_line = next(l for l in receipt["扣分关联"] if l["异常类别"] == "货损")
    damage_event_id = damage_line["成员事件"][0]

    # 3) 断线重试同一请求。
    banner("② 同批请求断线重试（相同批次号 + 相同内容）")
    retry = cli.post("/api/operations/merge-and-assess", scenario)
    retry_receipt = retry["receipt"]
    print(f"replayed={retry_receipt.get('replayed')} 回执={retry_receipt['回执编号']} "
          f"考核模式={retry['summary']['考核模式']}")
    checks.append(check("重试返回原回执且标记 replayed",
                        retry_receipt.get("replayed") is True
                        and retry_receipt["回执编号"] == receipt["回执编号"]))
    first_adj = (orchestrated.get("adjustment") or {}).get("id")
    retry_adj = (retry.get("adjustment") or {}).get("id")
    checks.append(check("重试返回同一考核结果（报告/差额待办均不重复产生）",
                        retry["assessment"]["id"] == orchestrated["assessment"]["id"]
                        and retry_adj == first_adj,
                        f"考核模式={retry['summary']['考核模式']}"))

    # 4) 仓库重传该次 08:15 异常。
    banner("③ 考核生成期间仓库重传 08:15 异常")
    reupload = cli.post("/api/exception-merges", {
        "batch_id": f"{tag}-0815-REUPLOAD",
        "承运商": "顺达物流",
        "考核周期": "2026-12",
        "items": [{
            "key": "wh-0815-reupload",
            "核并键": "G-0815-停装",
            "事件类型": "停装",
            "关联运单": waybill_id,
            "发生时间": "2026-12-02 08:15",
            "上报人": "李娜（武汉仓理货员）",
            "上报渠道": "仓库WMS（重传）",
            "来源编号": "WH-STOP-0815-02",
            "凭证": [{"凭证类型": "监控截图", "凭证名称": "0815装车区监控.png（重传）", "凭证编号": "CAM-0815-3"}],
        }],
    })
    ru_group = reupload["核并组"][0]
    ru_item = reupload["逐条结果"][0]
    print(f"重传回执={reupload['回执编号']} 状态={ru_item['处理状态']} "
          f"归并事故={ru_group['事故编号']}（原事故={stop_accident}）")
    checks.append(check("仓库重传归并到同一事故、不新增扣分",
                        ru_item["处理状态"] == "重传归并"
                        and ru_group["事故编号"] == stop_accident))

    # 5) 已审定周期接收回执 → 差额待办。
    banner("④ 已审定期间（2026-Q3）接收核并回执 → 差额待办")
    adj_result = cli.post("/api/performance/assess", {
        "承运商": "顺达物流",
        "考核周期": "2026-Q3",
        "receipts": [main_receipt_id],
        "auto_approve": True,
    })
    adj = adj_result.get("adjustment")
    print(f"考核模式：{adj_result['mode']}")
    if adj:
        print(json.dumps({
            "改分编号": adj["改分编号"],
            "考核周期": adj["考核周期"],
            "承运商": adj["承运商"],
            "原考核编号": adj["原考核编号"],
            "原综合得分": adj["原综合得分"],
            "拟调整得分": adj["拟调整得分"],
            "差额": adj["差额"],
            "差额方向": adj["差额方向"],
            "待办状态": adj["待办状态"],
            "关联事故": adj["关联事故"],
            "触发回执": adj["触发回执"],
        }, ensure_ascii=False, indent=2))
    checks.append(check("已审定周期保留留待复核的改分事项",
                        adj is not None and adj["待办状态"] == "待复核"
                        and adj["原综合得分"] == 92.5
                        and adj["拟调整得分"] == adj_result["score"]
                        and adj["差额"] == round(adj_result["score"] - 92.5, 1)))
    checks.append(check("原审定 PERF-0001 分数保持 92.5 未被改写",
                        cli.get("/api/performance/1")["综合得分"] == 92.5))

    # 差额待办幂等：再发一次同样的考核接收。
    adj_again = cli.post("/api/performance/assess", {
        "承运商": "顺达物流", "考核周期": "2026-Q3", "receipts": [main_receipt_id],
    })
    checks.append(check("同一改分事项重复提交只保留一条",
                        adj_again.get("adjustment") and adj_again["adjustment"]["id"] == adj["id"]))

    if args.adopt and adj:
        reviewed = cli.post(f"/api/score-adjustments/{adj['id']}/review",
                            {"decision": "采纳", "reviewer": "履约复核-周主管"})
        print(f"采纳结果：{reviewed['message']}；PERF-0001 新得分="
              f"{cli.get('/api/performance/1')['综合得分']} 版本={cli.get('/api/performance/1')['生效版本']}")

    # 6) 核对 12:00 独立货损依据与逐条追溯。
    banner("⑤ 核对 12:00 独立货损的原始凭证依据")
    trace = cli.get(f"/api/exception-merges/trace?event_id={damage_event_id}")
    ev = trace["原报告"]
    print(f"原报告 {ev['登记编号']}：上报人={ev['上报人']}，时间={ev['发生时间']}，"
          f"渠道={ev.get('上报渠道')}")
    for voucher in ev.get("佐证凭证", []):
        print(f"  凭证：[{voucher['凭证类型']}] {voucher['凭证名称']} 编号={voucher['凭证编号']}")
    print("核并轨迹：")
    for t in trace["核并轨迹"]:
        print(f"  - 回执 {t['回执编号']} / 组 {t['核并组编号']} / 事故 {t['事故编号']} / 角色 {t['在回执中的角色']}")
    checks.append(check("12:00 货损可逐条追溯上报人/时间/3 份佐证",
                        ev["上报人"] == "仓库装卸组-赵强"
                        and ev["发生时间"] == "2026-12-02 12:00"
                        and len(ev["佐证凭证"]) == 3
                        and any(v["凭证名称"] == "货损确认单1200.pdf" for v in ev["佐证凭证"])))
    checks.append(check("货损扣分关联的依据说明包含凭证",
                        "货损确认单1200.pdf" in damage_line["依据说明"]))

    # 7) 回执与待办列表回查。
    banner("⑥ 回执与差额待办列表回查")
    receipts = cli.get(f"/api/exception-merges?batch_id={main_batch_id}")
    adjustments = cli.get("/api/score-adjustments?carrier=顺达物流")
    print(f"批次 {main_batch_id} 回执数={receipts['total']}")
    print(f"顺达物流差额待办数={adjustments['total']}")
    checks.append(check("回执可按批次号检索", receipts["total"] >= 1))
    checks.append(check("差额待办可在列表中检索", adjustments["total"] >= 1))

    banner("核验结论")
    passed = sum(1 for c in checks if c)
    print(f"{passed}/{len(checks)} 项核对通过")
    if all(checks):
        print("🎉 场景全部核对通过：重复事件只扣一次、独立货损保留扣分、"
              "重试幂等、失败记录单列、已审定期间差额待办留痕、凭证可追溯。")
        return 0
    print("⚠️ 存在未通过核对项，请检查上方 ❌ 输出。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
