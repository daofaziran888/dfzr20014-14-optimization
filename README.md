# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 异常批量核并与履约考核联动

多方（司机、仓库、客服）对同一次停装/货损的重复上报，由批量核并归并为一起运输事故并生成**异常核并回执**；同一确认重复组在履约考核中至多扣一次分，12:00 独立货损等独立事故保留独立扣分资格。原报告不删除、不改写事实，回执收齐每份原报告的上报人、发生时间与原始凭证，可逐条回查；同批次号断线重试返回原回执，不新增核并与扣分；批内无法处理的记录以逐条结果单独返回，不影响其他记录。

```sh
# 批量核并（batch_id 为幂等键；items 支持 event_id 引用或内联报告+凭证；
# 核并组声明显式确认的重复成员）
curl -X POST http://127.0.0.1:8000/api/exception-merges \
  -H 'Content-Type: application/json' \
  -d '{"batch_id":"BATCH-0815-001","承运商":"顺达物流","考核周期":"2026-12",
       "核并组":[{"组键":"G-0815","成员":["drv-0815","wh-0815"]}],
       "items":[
         {"key":"drv-0815","事件类型":"停装","关联运单":"4","发生时间":"2026-12-02 08:15",
          "上报人":"王师傅（司机）","上报渠道":"司机端APP","凭证":["现场照片.jpg"]},
         {"key":"wh-0815","事件类型":"停装","关联运单":"4","发生时间":"2026-12-02 08:15",
          "上报人":"李娜（仓库）","上报渠道":"仓库WMS","来源编号":"WH-STOP-0815-02",
          "凭证":[{"凭证名称":"停装登记单.pdf","凭证编号":"STOP-REG-0815"}]}]}'

# 同时发出批量核并与考核审定（返回回执、已审定考核报告与扣分明细）
curl -X POST http://127.0.0.1:8000/api/operations/merge-and-assess \
  -H 'Content-Type: application/json' -d @batch.json

# 履约考核接口单独接收核并回执（按事故编号跨回执去重计分）
curl -X POST http://127.0.0.1:8000/api/performance/assess \
  -H 'Content-Type: application/json' \
  -d '{"承运商":"顺达物流","考核周期":"2026-12","receipts":["HB-20261202-0001"]}'

# 回执详情 / 原报告逐条追溯 / 差额待办（已审定周期的改分事项）
curl http://127.0.0.1:8000/api/exception-merges/HB-20261202-0001
curl 'http://127.0.0.1:8000/api/exception-merges/trace?event_id=7'
curl http://127.0.0.1:8000/api/score-adjustments
curl -X POST http://127.0.0.1:8000/api/score-adjustments/1/review \
  -H 'Content-Type: application/json' -d '{"decision":"采纳","reviewer":"复核主管"}'
```

主要接口：`POST /api/exception-merges`（另有 `/api/merge-batch`、`/api/merge/batch`、`/api/exception-merge/batch` 等别名）、`GET /api/exception-merges[/{ref}]`、`GET /api/exception-merges/trace`、`POST /api/exception-merges/report`（单条上报/重传归并）、`POST /api/performance/assess`、`POST /api/operations/merge-and-assess`、`GET /api/score-adjustments` 与 `POST /api/score-adjustments/{id}/review`。回执与待办同时注册为通用模块 `merge_receipt`、`score_adjustment`，可经 `/api/merge_receipt`、`/api/score_adjustment` 查询。

完整叙事场景（三份 08:15 报告、两份确认同一次、仓库重传、12:00 独立货损、断线重试、已审定周期差额待办、凭证回查）可用脚本对运行中的服务核验：

```sh
make run &                      # 或 bash backend/run.sh
python3 backend/scripts/run_merge_scenario.py --base-url http://127.0.0.1:8000
```

服务层确定性测试见 `backend/tests/test_merge_scenario.py`（随 `make test` 一起运行）。
