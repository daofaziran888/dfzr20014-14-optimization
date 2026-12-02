"""异常批量核并 + 履约考核联动的确定性场景测试。

完整复现业务叙事：
- 同一运单三份 08:15 停装报告，司机与仓库两份经显式凭证互证确认为同一次；
  第三份关系未确认，单列待人工核验；批内另有一条引用不存在报告的失败记录；
- 同批请求断线重试返回原回执，不新增核并/扣分；
- 考核生成期间仓库重传该次异常（同来源编号），归并到同一事故；
- 另有 12:00 实际独立货损，保留独立扣分资格；
- 核并回执驱动考核：同一确认重复组至多扣一次，评分按去重事故计算；
- 已审定周期（2026-Q3 种子报告 PERF-0001）不改写，生成差额待办并可复核采纳；
- 原报告的上报人、发生时间、佐证始终可逐条回查，已审定原报告可回查。
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path


class MergeScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "merge-test.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = Path(db_path)
        store.path.parent.mkdir(parents=True, exist_ok=True)
        from contextlib import closing
        from app.seed import SEED_ROWS
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

        from app.services.merge import MergeService
        from app.services.performance import PerformanceService
        from app.services.adjustment import ScoreAdjustmentService
        from app.services.incident import IncidentService
        from app.services.waybill import WaybillService
        from app.store import store as store_singleton
        self.merge_svc = MergeService()
        self.perf_svc = PerformanceService()
        self.adj_svc = ScoreAdjustmentService()
        self.incident_svc = IncidentService()
        self.waybill_svc = WaybillService()
        self.store = store_singleton

        wb, missing = self.waybill_svc.create_entry({
            "调度单号": "DISP-MERGE-0815",
            "实际装车时间": "2026-12-02 07:50",
            "预计到达": "2026-12-05 18:00",
            "备注说明": "08:15停装场景专用运单",
        })
        self.assertEqual(missing, [])
        self.waybill_id = str(wb["id"])

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 场景夹具 ────────────────────────────────────────────────────────

    def scenario_batch(self, batch_id: str = "BATCH-0815-MAIN") -> dict:
        wb = self.waybill_id
        return {
            "batch_id": batch_id,
            "承运商": "顺达物流",
            "考核周期": "2026-12",
            "经办人": "考核系统",
            "核并组": [
                {
                    "组键": "G-0815-停装",
                    "结论": "司机现场照片/GPS轨迹与仓库监控/停装登记单互证，确认是同一次08:15停装",
                    "成员": ["drv-0815", "wh-0815"],
                }
            ],
            "items": [
                {
                    "key": "drv-0815",
                    "事件类型": "停装",
                    "异常类别": "停装",
                    "关联运单": wb,
                    "发生时间": "2026-12-02 08:15",
                    "上报人": "王师傅（司机）",
                    "上报渠道": "司机端APP",
                    "来源编号": "DRV-STOP-0815-01",
                    "地点": "武汉阳逻仓库装车位3",
                    "凭证": [
                        {"凭证类型": "现场照片", "凭证名称": "0815停装现场.jpg", "凭证编号": "PH-DRV-1"},
                        "GPS轨迹截图_0815.png",
                    ],
                    "备注说明": "装车流程中断，车辆等待仓库指令",
                },
                {
                    "key": "wh-0815",
                    "事件类型": "停装",
                    "异常类别": "停装",
                    "关联运单": wb,
                    "发生时间": "2026-12-02 08:15",
                    "上报人": "李娜（武汉仓理货员）",
                    "上报渠道": "仓库WMS",
                    "来源编号": "WH-STOP-0815-02",
                    "地点": "武汉阳逻仓库装车位3",
                    "凭证": [
                        {"凭证类型": "监控截图", "凭证名称": "0815装车区监控.png", "凭证编号": "CAM-0815-3"},
                        {"凭证类型": "停装登记单", "凭证名称": "停装登记单-WB0815.pdf", "凭证编号": "STOP-REG-0815"},
                    ],
                    "备注说明": "仓库同步登记停装，与司机所报为同一事件",
                },
                {
                    "key": "third-0815",
                    "事件类型": "停装",
                    "异常类别": "停装",
                    "关联运单": wb,
                    "发生时间": "2026-12-02 08:15",
                    "上报人": "客服小陈（转述货主）",
                    "上报渠道": "客服工单",
                    "来源编号": "CS-0815-03",
                    "地点": "武汉阳逻仓库（位置描述与装车区不一致）",
                    "凭证": [],
                    "需人工核验": True,
                    "备注说明": "电话转述，无法提供佐证，与已确认组关系待核",
                },
                {
                    "key": "cargo-1200",
                    "事件类型": "货损",
                    "异常类别": "货损",
                    "关联运单": wb,
                    "发生时间": "2026-12-02 12:00",
                    "上报人": "仓库装卸组-赵强",
                    "上报渠道": "仓库WMS",
                    "来源编号": "WH-DAMAGE-1200-04",
                    "地点": "武汉阳逻仓库卸货区",
                    "凭证": [
                        {"凭证类型": "破损照片", "凭证名称": "1200货损外包装破损.jpg", "凭证编号": "DMG-PH-1"},
                        {"凭证类型": "开箱视频", "凭证名称": "1200开箱核验.mp4", "凭证编号": "DMG-VID-2"},
                        {"凭证类型": "货损单", "凭证名称": "货损确认单1200.pdf", "凭证编号": "DMG-FORM-3"},
                    ],
                    "confirmed": True,
                    "备注说明": "中午卸货时发现电子元器件外包装破损，独立于上午停装",
                },
                {"key": "bad-ref", "event_id": 999999},
            ],
        }

    def reupload_batch(self) -> dict:
        return {
            "batch_id": "BATCH-0815-REUPLOAD",
            "承运商": "顺达物流",
            "考核周期": "2026-12",
            "items": [
                {
                    "key": "wh-0815-reupload",
                    "核并键": "G-0815-停装",
                    "事件类型": "停装",
                    "关联运单": self.waybill_id,
                    "发生时间": "2026-12-02 08:15",
                    "上报人": "李娜（武汉仓理货员）",
                    "上报渠道": "仓库WMS（重传）",
                    "来源编号": "WH-STOP-0815-02",
                    "凭证": [
                        {"凭证类型": "监控截图", "凭证名称": "0815装车区监控.png（重传）", "凭证编号": "CAM-0815-3"},
                    ],
                    "备注说明": "考核生成期间仓库重传同一异常",
                }
            ],
        }

    # ── 1. 批量核并回执与去重语义 ───────────────────────────────────────

    def test_batch_merge_groups_duplicates_and_isolates_failures(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch())

        self.assertTrue(receipt["回执编号"].startswith("HB-"))
        self.assertEqual(receipt["处理结果"], "部分处理")  # 含 1 条失败
        self.assertEqual(receipt["报告总数"], 5)
        self.assertEqual(receipt["失败数"], 1)
        self.assertEqual(receipt["待核验数"], 1)
        self.assertEqual(receipt["核并组数"], 1)
        self.assertEqual(receipt["扣分事故数"], 2)  # 08:15 停装组 + 12:00 独立货损
        self.assertEqual(receipt["扣分合计"], 6)

        group = receipt["核并组"][0]
        self.assertEqual(group["异常类别"], "停装")
        self.assertEqual(group["发生时间"], "2026-12-02 08:15")
        self.assertEqual(len(group["成员"]), 2)
        roles = {m["归并角色"] for m in group["成员"]}
        self.assertEqual(roles, {"主报告", "重复报告"})
        reporters = {m["上报人"] for m in group["成员"]}
        self.assertIn("王师傅（司机）", reporters)
        self.assertIn("李娜（武汉仓理货员）", reporters)
        # 两份原始凭证各自收进回执：司机 2 份 + 仓库 2 份 = 4 条凭证记录。
        self.assertEqual(len(group["原始凭证"]), 4)
        self.assertTrue(all(v.get("凭证名称") for v in group["原始凭证"]))

        # 逐条结果：失败记录有单独原因；第三份 08:15 待核验；货损独立保留。
        by_key = {r["条目键"]: r for r in receipt["逐条结果"]}
        self.assertEqual(by_key["bad-ref"]["处理状态"], "处理失败")
        self.assertIn("不存在", by_key["bad-ref"]["原因"])
        self.assertEqual(by_key["third-0815"]["处理状态"], "待人工核验")
        self.assertIsNone(by_key["third-0815"]["事故编号"])
        self.assertEqual(by_key["cargo-1200"]["处理状态"], "独立保留")
        self.assertEqual(by_key["drv-0815"]["处理状态"], "已核并")
        self.assertEqual(by_key["wh-0815"]["处理状态"], "已核并")

        # 扣分关联逐起关联事故，且 12:00 货损依据含全部佐证。
        lines = receipt["扣分关联"]
        by_acc = {line["异常类别"]: line for line in lines}
        self.assertEqual(set(by_acc), {"停装", "货损"})
        stop_line = by_acc["停装"]
        self.assertEqual(stop_line["扣分"], 3)
        self.assertEqual(stop_line["涉及报告数"], 2)
        self.assertEqual(stop_line["凭证数"], 4)
        damage_line = by_acc["货损"]
        self.assertEqual(damage_line["发生时间"], "2026-12-02 12:00")
        self.assertEqual(damage_line["凭证数"], 3)
        self.assertIn("1200货损外包装破损.jpg", damage_line["依据说明"])

        # 新登记 4 条原报告（坏引用不登记），种子 3 条保留。
        incident_rows = self.store.rows("incident")
        self.assertEqual(len(incident_rows), 7)

    def test_same_batch_retry_is_idempotent(self):
        body = self.scenario_batch("BATCH-RETRY")
        first = self.merge_svc.merge_batch(body)
        second = self.merge_svc.merge_batch(dict(body))

        self.assertTrue(second.get("replayed"))
        self.assertEqual(second["回执编号"], first["回执编号"])
        self.assertEqual(second["核并组"][0]["事故编号"], first["核并组"][0]["事故编号"])
        receipt_rows = [r for r in self.store.rows("merge_receipt") if r["批次号"] == "BATCH-RETRY"]
        self.assertEqual(len(receipt_rows), 1)
        # 重试没有新增任何事件/组/扣分。
        self.assertEqual(len(self.store.rows("incident")), 7)
        self.assertEqual(
            sum(len(r.get("核并组", [])) for r in self.store.rows("merge_receipt")), 1
        )

    def test_same_batch_id_different_content_conflicts(self):
        self.merge_svc.merge_batch(self.scenario_batch("BATCH-CONFLICT"))
        changed = self.scenario_batch("BATCH-CONFLICT")
        changed["items"][0]["发生时间"] = "2026-12-02 09:00"
        from app.services.merge import MergeConflict
        with self.assertRaises(MergeConflict):
            self.merge_svc.merge_batch(changed)

    def test_warehouse_reupload_merges_into_same_accident(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch("BATCH-MAIN"))
        stop_accident = receipt["核并组"][0]["事故编号"]

        reupload = self.merge_svc.merge_batch(self.reupload_batch())
        self.assertEqual(reupload["处理结果"], "全部核并")
        self.assertEqual(len(reupload["核并组"]), 1)
        re_group = reupload["核并组"][0]
        self.assertTrue(re_group.get("归并到已有组"))
        self.assertEqual(re_group["事故编号"], stop_accident)

        result = reupload["逐条结果"][0]
        self.assertEqual(result["处理状态"], "重传归并")
        self.assertEqual(result["事故编号"], stop_accident)

        # 原回执的确认组仍只有两份不同原报告；同一来源编号的重传在事件上留痕。
        original = self.merge_svc.get_receipt(receipt["id"])
        canonical_group = next(g for g in original["核并组"] if g["事故编号"] == stop_accident)
        self.assertEqual(len(canonical_group["成员"]), 2)
        warehouse_event = self.incident_svc.get_entry(
            next(m["event_id"] for m in canonical_group["成员"] if "李娜" in m["上报人"])
        )
        self.assertEqual(warehouse_event["重传次数"], 1)
        self.assertEqual(warehouse_event["事故编号"], stop_accident)

    def test_failed_items_are_isolated_in_batch(self):
        body = {
            "batch_id": "BATCH-ISOLATE",
            "承运商": "快捷货运",
            "考核周期": "2026-12",
            "items": [
                {"key": "ok-damage", "事件类型": "货损", "关联运单": "1",
                 "发生时间": "2026-12-02 13:00", "上报人": "孙丽",
                 "凭证": ["货损照片.jpg"]},
                {"key": "bad-ref", "event_id": 424242},
                {"key": "bad-missing-time", "事件类型": "延误", "关联运单": "1"},
            ],
        }
        receipt = self.merge_svc.merge_batch(body)
        self.assertEqual(receipt["处理结果"], "部分处理")
        self.assertEqual(receipt["失败数"], 2)
        self.assertEqual(receipt["扣分事故数"], 1)
        statuses = {r["条目键"]: r["处理状态"] for r in receipt["逐条结果"]}
        self.assertEqual(statuses["ok-damage"], "独立保留")
        self.assertEqual(statuses["bad-ref"], "处理失败")
        self.assertEqual(statuses["bad-missing-time"], "处理失败")

    # ── 2. 考核审定接收回执、去重计分与已审定周期改分 ───────────────────

    def test_assessment_uses_dedup_accidents_and_links_each_line(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch("BATCH-SCORE"))
        result = self.perf_svc.assess_from_receipts(
            "顺达物流", "2026-12", [receipt["id"]], auto_approve=True,
        )
        self.assertIn("已同时完成", result["mode"])
        assessment = result["assessment"]
        self.assertEqual(assessment["status"], "已确认")
        self.assertEqual(assessment["承运商"], "顺达物流")
        self.assertEqual(result["accident_count"], 2)
        self.assertEqual(result["penalty"], 6)

        from app.services.rating import RatingService
        rating = RatingService().get_composite_score("顺达物流")
        expected = round(rating * 0.70 + (100 - 6) * 0.30, 1)
        self.assertEqual(result["score"], expected)
        self.assertEqual(assessment["综合得分"], expected)
        self.assertEqual(len(assessment["扣分明细"]), 2)
        # 每起扣分都逐起关联到运输事故编号与原始凭证依据。
        for line in assessment["扣分明细"]:
            self.assertTrue(line["事故编号"].startswith(("ACC-", "ACC-SOLO-")))
            self.assertGreaterEqual(line["凭证数"], 1)
        damage = next(l for l in assessment["扣分明细"] if l["异常类别"] == "货损")
        self.assertEqual(damage["发生时间"], "2026-12-02 12:00")

        # 重复提交同一回执：考核报告幂等更新，不产生第二份报告。
        again = self.perf_svc.assess_from_receipts(
            "顺达物流", "2026-12", [receipt["id"]], auto_approve=True,
        )
        self.assertEqual(again["assessment"]["id"], assessment["id"])
        perf_12 = [r for r in self.store.rows("performance")
                   if r["承运商"] == "顺达物流" and r["考核周期"] == "2026-12"]
        self.assertEqual(len(perf_12), 1)

        # 把重传回执一并送入考核：按事故编号去重后仍是 2 起、扣 6 分。
        reupload = self.merge_svc.merge_batch(self.reupload_batch())
        # reupload 夹具的批次号固定，使用独立库时本测试内首次创建即可。
        merged_assess = self.perf_svc.assess_from_receipts(
            "顺达物流", "2026-12", [receipt["id"], reupload["id"]], auto_approve=True,
        )
        self.assertEqual(merged_assess["accident_count"], 2)
        self.assertEqual(merged_assess["penalty"], 6)

    def test_approved_period_creates_pending_score_adjustment(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch("BATCH-ADJ"))
        # 种子 PERF-0001：顺达物流 2026-Q3，先经既有审定动作定稿为 92.5 分。
        approved, msg = self.perf_svc.run_action(1, "审定考核")
        self.assertIsNotNone(approved, msg)
        base = self.store.find("performance", 1)
        self.assertEqual(base["考核周期"], "2026-Q3")
        self.assertEqual(base["status"], "已确认")
        self.assertEqual(base["综合得分"], 92.5)

        result = self.perf_svc.assess_from_receipts(
            "顺达物流", "2026-Q3", [receipt["id"]], auto_approve=True,
        )
        self.assertEqual(result["mode"], "已审定期间-保留改分待复核")
        # 原审定报告分数不被改写。
        base_after = self.store.find("performance", 1)
        self.assertEqual(base_after["综合得分"], 92.5)
        self.assertEqual(base_after["status"], "已确认")

        adj = result["adjustment"]
        self.assertIsNotNone(adj)
        self.assertEqual(adj["待办状态"], "待复核")
        self.assertEqual(adj["原综合得分"], 92.5)
        self.assertEqual(adj["拟调整得分"], result["score"])
        self.assertEqual(adj["差额"], round(result["score"] - 92.5, 1))
        self.assertEqual(set(adj["关联事故"]), {l["事故编号"] for l in result["deduction_lines"]})
        self.assertIn(receipt["回执编号"], adj["触发回执"])

        # 同一核并结论重复触发：只保留同一条待办。
        again = self.perf_svc.assess_from_receipts(
            "顺达物流", "2026-Q3", [receipt["id"]], auto_approve=True,
        )
        self.assertEqual(again["adjustment"]["id"], adj["id"])
        adj_rows = [r for r in self.store.rows("score_adjustment") if r["考核周期"] == "2026-Q3"]
        self.assertEqual(len(adj_rows), 1)

        # 复核采纳：拟得分回写原审定报告并升版本，待办闭环。
        reviewed, msg = self.adj_svc.review(adj["id"], "采纳", "履约复核-周主管")
        self.assertIsNotNone(reviewed, msg)
        self.assertEqual(reviewed["status"], "已采纳")
        base_applied = self.store.find("performance", 1)
        self.assertEqual(base_applied["综合得分"], result["score"])
        self.assertEqual(base_applied["生效版本"], "v2")
        self.assertEqual(len(base_applied["改分记录"]), 1)

        # 已复核待办不能重复处理。
        second, err = self.adj_svc.review(adj["id"], "采纳")
        self.assertIsNone(second)
        self.assertIn("已复核", err)

    def test_reject_adjustment_keeps_approved_score(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch("BATCH-REJECT"))
        approved, msg = self.perf_svc.run_action(1, "审定考核")
        self.assertIsNotNone(approved, msg)
        result = self.perf_svc.assess_from_receipts("顺达物流", "2026-Q3", [receipt["id"]])
        adj = result["adjustment"]
        self.assertIsNotNone(adj, result["mode"])
        reviewed, msg = self.adj_svc.review(adj["id"], "驳回", "履约复核-周主管")
        self.assertIsNotNone(reviewed, msg)
        self.assertEqual(reviewed["status"], "已驳回")
        self.assertEqual(self.store.find("performance", 1)["综合得分"], 92.5)

    # ── 3. 逐条追溯与原报告回查 ─────────────────────────────────────────

    def test_original_reports_remain_traceable_after_merge_and_approval(self):
        receipt = self.merge_svc.merge_batch(self.scenario_batch("BATCH-TRACE"))
        damage_line = next(l for l in receipt["扣分关联"] if l["异常类别"] == "货损")
        damage_event_id = damage_line["成员事件"][0]

        traced = self.merge_svc.trace_event(damage_event_id)
        self.assertIsNotNone(traced)
        event = traced["原报告"]
        self.assertEqual(event["上报人"], "仓库装卸组-赵强")
        self.assertEqual(event["发生时间"], "2026-12-02 12:00")
        self.assertEqual(len(event["佐证凭证"]), 3)
        self.assertTrue(traced["核并轨迹"])
        self.assertEqual(traced["核并轨迹"][0]["事故编号"], damage_line["事故编号"])

        # 司机原报告走既有审定动作（提交事件 → 已确认），审定后仍可回查。
        driver_result = next(r for r in receipt["逐条结果"] if r["条目键"] == "drv-0815")
        driver_eid = driver_result["event_id"]
        approved, msg = self.incident_svc.run_action(driver_eid, "提交事件")
        self.assertIsNotNone(approved, msg)
        self.assertEqual(approved["status"], "已确认")
        driver = self.incident_svc.get_entry(driver_eid)
        self.assertEqual(driver["上报人"], "王师傅（司机）")
        self.assertEqual(len(driver["佐证凭证"]), 2)
        self.assertEqual(driver["事故编号"], receipt["核并组"][0]["事故编号"])

        trace_driver = self.merge_svc.trace_event(driver_eid)
        self.assertEqual(len(trace_driver["核并轨迹"]), 1)
        self.assertEqual(trace_driver["核并轨迹"][0]["回执编号"], receipt["回执编号"])
        # 通用资源接口同样可回查原报告。
        via_generic = self.incident_svc.get_entry(driver_eid)
        self.assertIsNotNone(via_generic)
        self.assertEqual(via_generic["备注说明"], "装车流程中断，车辆等待仓库指令")
        self.assertEqual(via_generic["上报渠道"], "司机端APP")


if __name__ == "__main__":
    unittest.main(verbosity=2)
