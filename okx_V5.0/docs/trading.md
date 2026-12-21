# M04–M07 交易核心接口

仅本地 Python 与隔离 SQLite 库。回放（replay）或纸面（paper）只允许带明确身份的模拟器，影子（shadow）可以计算但不投递。没有交易所、凭据、通知、解锁或自动补单入口。传输对象使用第 07 章字段。金额、数量、费率、价格为十进制字符串。UTC 时间用 ISO 8601，方向用 buy/sell 和正数量表示。

## 接入第 08 章

M08 提供独立模拟端 `venue`，其格式见下节。每个独立运行把两个库放在新的目录，重启时用同一文件、同一环境、账户和运行编号。下例在已有输出目录内写入交易记录。每次新建账户显式给出期初参数，重复相同初始化不重置状态。

```python
from v5.strategy import scenario_round
from v5.trading import (
    TradingEngine, PERP, SPOT, synthetic_limits, synthetic_context, header,
)

engine = TradingEngine("trading.sqlite3", account_id="sim-A", run_id="case-01",
                       environment="offline", mode="replay")
engine.initialize(cash="0", collateral="1000", multiplier="0.001",
                  leverage=5, maintenance_rate="0.005")
limits = synthetic_limits()
data = scenario_round("market.sqlite3", "2026-01-01T07:00:00Z")
at = "2026-01-01T07:00:09Z"
check = engine.reconcile(at, venue.read_account(at))
assert check["status"] == "matched"
account = check["account"]
plan = engine.plan_round("D1", "2026-01-01T07:00:11Z", data, account,
                         demand="10", limits=limits)

def current(now):
    return synthetic_context(now, account=account, run_id="case-01",
                             markets={PERP: data["market"]}, specs={PERP: data["spec"]},
                             fees={PERP: data["fee"]}, mode="replay")

approval = engine.review_batch(plan, current("2026-01-01T07:00:12Z"))
assert approval["action"] == "allow"
sent = engine.submit(plan, approval, venue, lambda: current("2026-01-01T07:00:13Z"))
client = plan["intents"][0]["client_order_id"]
# 以下回报、结算和独立账户由模拟器提供。
engine.on_report(first_report)
engine.cancel(client, venue, "2026-01-01T07:00:16Z")
engine.on_report(second_report)
engine.on_report(canceled_report)
engine.settle(funding_event, bill, source="scenario")
```

- `plan_round(decision_id, decision_at, data, account, *, demand, limits)` 接收 M03 的 scenario_round 结果，需求为**带符号目标总量**。下一轮换用 U+9 全量对账得到的账户和新数据，传 `demand="6"`。结果字典有 snapshot、target、intents、reasons、calculations、status，状态为 PLANNED、HOLD、NO_NEW_DECISION 或 BLOCKED。缺观点不执行退出。只有 PLANNED 进入审批。目标与意图的编号由系统确定，别假设客户号等于讲解代号 C1。
- 多腿使用 `engine.plan(decision_id, decision_at, *, as_of, account, signals, risk, markets, specs, fees, limits, demand, forecast=None, features=None, status="TARGET")`。signals、markets、specs、fees、demand、features 均为产品标识到对应对象的映射，按 markets 的顺序和 risk.instrument_ids 核对。风险与预测是单个组合对象。无观点或保持分别用 NO_NEW_DECISION 和 HOLD。引擎按账户、小时去重，拒绝同编号换内容。
- `review_batch(plan, context)` 返回冻结的 RiskDecision 字典，完整清单和独立重算证据保存在交易库。修改审批、数量、上下文或边界条件均不得沿用。用 `context["margin_ok"] = False` 模拟独立保证金核查失败。用 `context["heartbeat_ok"] = False` 或替换 `context["account"]` 模拟登记后变化。每个意图临发前都会调用传入的零参数函数读取最新账本和市场，必须是新鲜证据。真实账户或缺标志一律拒绝。
- `submit(plan, approval, venue, get_context)` 返回字典，含 sent（本次实际投递次数）、results（按意图列出客户号及进度）、reasons。回报丢失时执行 `engine.query(client, venue, now)`，查无记录仍冻结。撤销和查询返回各自的结果字典。`state()` 读回 cash、collateral、btc、contracts、spot_entry、perp_entry、fees、funding、realized_pnl、orders（最新 OrderUpdate 列表）、open_orders、protection、fills、entries、locks、cursor。`audit()` 按顺序返回含 kind、at、payload 的审计记录列表。重启创建新实例后重新对账，不能复发旧指令。用 `close()` 关闭连接。

## M08 模拟端与报告

模拟对象须有 `offline = True`、`account_id`、`run_id`，与 TradingEngine 一致。只接收环境 offline。方法 `send_order(request)`、`cancel_order(ref)`、`query_order(ref)` 各接受一个字典。request 含 environment、account_id、run_id、client_order_id、instrument_id、send_at、intent（完整 OrderIntent）、trade_plan（本腿的 entry_price、stop_price、exit_signal）。ref 含相同身份、client_order_id、instrument_id、order_id（未知为 None）、send_at。

- 成功受理或查到原单时，方法直接返回下列回报字典，M06 自动接收。`cancel_order` 仅收到撤单受理时可返回 `{"accepted": True}`，此时剩余量继续占用。发送已送达但应答丢失时抛出 `TimeoutError` 或返回 None。查询无记录返回 None，查到多份回报可按顺序返回列表。后续异步事件逐次交 `engine.on_report(report)`，逐笔成交自动持久化到 M07。不要再次计算手续费或从本地账本构造模拟端证据。
- 下列 `header(at, version)` 只用于生成事件头，三个时间相同，valid_until 为 None。时间不同的模拟应传实际值。每个订单的 exchange_sequence 为非负整数，单调递增，有可靠来源。取消终态 filled_quantity 保留累计量。无成交的受理回报 fills、protection 均为空列表，avg_fill_price 可为 None。
- protection 表示当前账户完整保护列表，首笔回执覆盖 4 张，第二笔和撤销终态均为 6 张。只有已生效、反向、只减仓、明确标记价触发和数量相符的保护才算覆盖，禁止把委托受理当保护。

```python
t = "2026-01-01T07:00:15Z"
order = plan["intents"][0]
scope = {"environment": "offline", "account_id": "sim-A", "run_id": "case-01"}
first_report = {
    **scope,
    "update": {
        **header(t, "sim-1"), "order_id": "O1", "client_order_id": client,
        "order_intent_id": order["order_intent_id"], "status": "partially_filled",
        "filled_quantity": "4", "avg_fill_price": "50000", "event_time": t,
        "received_at": t, "exchange_sequence": 2,
    },
    "fills": [{
        **header(t, "sim-1"), "fill_id": "F1", "order_id": "O1", "instrument_id": PERP,
        "side": "buy", "quantity": "4", "price": "50000", "fee_amount": "0.20",
        "fee_asset": "USDT", "liquidity_role": "taker", "fill_time": t,
        "received_at": t, "exchange_sequence": 2,
    }],
    "protection": [{
        "order_id": "P1", "instrument_id": PERP, "side": "sell", "quantity": "4",
        "trigger_price": "49000", "trigger_source": "mark_price",
        "reduce_only": True, "active": True,
    }],
}
t = "2026-01-01T08:00:00Z"
funding_event = {
    **header(t, "sim-1"), "instrument_id": PERP, "funding_time": t,
    "funding_rate": "0.0001", "mark_price_at_settlement": "50000",
    "funding_interval_hours": 8, "version": "sim-1",
}
bill = {"bill_id": "B1", "instrument_id": PERP, "funding_time": t,
        "amount": "-0.03", "asset": "USDT"}
```

`read_account(as_of)` 返回独立快照。期初 orders、fills、funding、protection、transfers 均为空列表。期末 orders 含原单最新撤销终态，fills 为完整两笔 FillEvent，funding 为原始账单列表。现金和抵押品不可重复计入。初始永续仓位为 0 时 used_margin 和 maintenance_margin 为 "0"，available_balance 为 "1000"。现货成交时补齐现货对应的 marks。示例中的时序与参数只供离线核对。

```python
external = {
    **scope, "as_of": "2026-01-01T08:00:09Z", "version": "external-A1",
    "complete": True, "cursor": None, "watermark_before": 4, "watermark_after": 4,
    "cash": "0", "collateral": "999.67", "btc": "0", "contracts": "6",
    "spot_entry": "0", "perp_entry": "50000", "available_balance": "939.67",
    "used_margin": "60", "maintenance_margin": "1.5", "marks": {PERP: "50000"},
    "orders": [canceled_report["update"]], "fills": [fill1, fill2],
    "protection": canceled_report["protection"], "funding": [bill], "transfers": [],
}
```

`reconcile(as_of, external)` 输出 status、differences、account。缺页或核对中水位变化为 pending，确定差异为 mismatch，全部一致才是 matched。冻结单独保存，matched 本身无权解冻。第 08 章合成时钟为收盘后第 9 秒核账、第 10 秒截止、第 11 秒计划、第 12 秒审批、第 13 秒临发，成交按第 15、17 秒交给 OMS。所有合成限额均须显式调用 synthetic_limits()，保留完整输入作为 F05，禁止作为任何账户参数。

## F05 合成试算

以下数值只用于 `synthetic_limits()` 的本地样例。每次保存完整配置、决策快照、风控快照与签发时点。模式限 offline 下的 replay、paper、shadow，shadow 不投递。仅支持 BTC 现货和 USDT 线性永续，示例为逐仓 5 倍。未提供密钥或网络执行入口。重启、未核账、未授权、未知结果、时钟异常和失效证据均不能沿用原审批扩仓。

| 维度 | 合成值 |
| --- | --- |
| 风险预算 | 单次新增最多净值 2%，每腿、同一 BTC 和组合各 12.50 USDT，日内 25 USDT，近 24 小时 100 USDT，额外压力每 BTC 250 USDT |
| 敞口和容量 | 总敞口、净敞口绝对值和集中度各不超过净值 1 倍，单单和 60 秒窗口名义金额各 100000 USDT，窗口不超过 6 单，保证金缓冲 10 USDT |
| 报价与数量 | 价差上限 50 bp，滑点上限 10 bp，价格带 100 bp，现货深度 1 BTC，永续 1000 张，严格按各产品刻度、乘数和门槛 |
| 质量与时效 | 规则 1 小时，至少 4 个有效样本，缺失比上限 0.1，行情年龄小于 30 秒，时钟偏差上限 500 毫秒，心跳年龄小于 10 秒，账户期限 60 秒，意图期限 20 秒，审批期限 10 秒 |
| 状态 | NORMAL，CAUTION 时新增额度再乘 0.5，回撤达到 25% 禁增，强制预测和保护。尾损检查在样例中未额外启用，启用时必须传入完整情景和阈值 |

日内损失按 UTC，滚动损失看前 24 小时。M07 在完整匹配后，按扣除外部净资金流的权益记录窗口内峰值相对当前值的回落。跨窗带入边界前一条有效观测。M04 扣减这两项，M05 分别采用本地观测和监督输入中较大的损失。两次对账之间没有观测的净值路径未知。工程参数未经任何真实账户批准。

## 核验

在 v5.0 根目录执行 `python -B -m pytest -q -p no:cacheprovider tests/test_trade_planning.py tests/test_trade_execution.py tests/test_trade_ledger.py`。交易测试使用临时库、真实的本地 M08 模拟器和显式故障注入。风险审批、临发与落账分别查验。断线、重启或锁定后可查询原单与继续记账，核账一致本身不解除冻结。

## 冻结与中断处理

- `DELEVERAGING` 的普通只减仓单按每条可达路径比较已有总敞口、净敞口绝对值、最大集中度、保证金与维持保证金缺口。用平仓费用、成交偏离和保护成本的较大估值扣减净值，不给零成交路径新加费用。既有超限仅在风险不恶化、实际减量严格降低总敞口时才可通过。反向仓位解除对冲使风险上升、活动开仓单、档位不合法、保护不足和无法验证的执行条件仍拒绝。
- `synthetic_limits(risk_state="RECOVERY", recovery_fraction="0.5")` 仅给出试算降额。审批和临发另需同一运行的 `recovery_event`，相等的 `recovery_fraction`，明确的 `recovery_approved`、`cooldown_complete`，完整重对账及无锁证据。双腿先按整批缩小共同额度，再扣减已分配部分。
- 交易库同目录的 `.trading.sqlite3.dispatch.guard` 是空文件。操作系统在投递方持有单写锁期间禁止另一进程回收登记。异常退出后，仅 `registered` 且没有 `send_at` 的记录可在排除活写者后改为未发。所有可能已发记录只查原号。回放续播的 `engine.resume_checkpoint()` 限同一 sim-A 纯历史 replay。核验源码、检查点、两端摘要和事件链后，还需同刻独立对账通过。已签发的审批被撤销，只有检查点后的新小时可重新决策。
- 保护触发后，若同品种尚有普通只减仓订单，须先独立重查完整账户。确认仓位为零、已无该品种保护、无新增风险挂单、无冻结且原普通单匹配时，使用 `engine.cancel(client, venue, now, get_context=read_current_context)`。授权、时钟和账户在申请时重查。撤单受理仍占用，直到原单权威终态到达。保护委托没有撤销入口。
- 断点和边界复验见 `tests/test_trade_checkpoint.py` 与 `tests/test_trade_safety.py`。断点测试期间若替换源码，恢复将因代码版本改变而被阻断。


### HALT 和尾部损失

HALT 只处理当次明确请求的安全减仓。审批与临发都要传入 `synthetic_context(..., risk_state="HALT", halt_reduce_for="D2")`，其中 D2 为本次决策号。只允许当前账户已匹配、无锁、仓位和有效保护均可核实的普通只减仓批次。逐路径核验与 DELEVERAGING 相同。漏传、换号、旧批准或非只减仓的请求不能放行。HALT 不主动发单、不清除原锁、不切回正常状态。

第 08 章默认 `tail_required=False`、`tail=None`。提供任何 `tail` 配置都执行独立尾损核算；显式要求 `tail_required=True` 时缺整组证据返回 `tail.missing_evidence`。缺情景、概率质量不等于 1、计价或期限错误分别拒绝为 `tail.missing_scenario`、`tail.probability_mass`、`tail.unit_or_horizon`。超过损失限额返回 `risk.tail`。没有从 HALT、只减仓或账户已超限推导出的尾损豁免。

