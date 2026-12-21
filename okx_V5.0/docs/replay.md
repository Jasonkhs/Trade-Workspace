# 离线回放、模拟账户与监控交接

## 启动

在 v5.0 根目录使用 Python 3.12 或更高版本。系统创建全新运行目录，保留输入、逐轮决策、模拟成交、账本、独立对账与事件证据。没有账户连接、凭据、真实通知、解冻或实盘入口。示例教学数值只适用于本地模拟。

- Windows 用户可主动双击 [OKX-V5.cmd](../OKX-V5.cmd)。入口会切换至文件所在目录，调用本机 `python.exe` 全新运行第 08 章，成功后只打开本次生成的 `dashboard.html`。无需启动服务或登录。运行失败会保留错误，拒绝打开其它运行的看板。开发核验使用 `.\OKX-V5.cmd --no-open`，等价于 `python -B run.py desktop --no-open`，均不会自动打开浏览器。
- `python -B run.py replay` 按 [第 08 章](../examples/chapter08.json) 的无故障合成样例运行。控制台会给出本次目录及看板路径。其它运行各自有独立目录，不会默认读取上次结果。
- `python -B run.py replay --mode shadow` 只计算目标和审批，不发出委托。改为 `--mode paper` 使用隔离纸面账户。默认 `replay` 亦只投递给本地模拟器。
- `python -B run.py replay --scenario examples/multi_hour.json` 演示多小时变化、分档成交和退出。
- `python -B run.py replay --fault timeout` 在送达后丢失受理回执，按原客户号补查。可选故障包括 `reject`、`timeout`、`duplicate`、`revision`、`changed-account`、`missing-fill`、`no-quote`、`protection-gap`、`funding-sign`、`heartbeat-loss`、`clock-drift` 和 `venue-reject`。一次一项，按新目录运行。
- `python -B run.py replay --stop-after-first-fill --output runs/paused-01` 在首笔成交处理完成后停止。然后 `python -B run.py resume runs/paused-01` 从相同检查点继续。代码、输入、交易数据库、事件流、账户、运行身份和模拟器状态必须一致。已完成的运行不能覆盖或续发。
- `python -B run.py dashboard runs/paused-01` 从已完成的同一次回放读数。输出仅作离线观察。
- `python -B run.py study --help` 查看独立现货研究和 Freqtrade 对照入口。与永续合约的合成脚本分开评估。

### 自定义逐时场景

复制 [多小时示例](../examples/multi_hour.json) 并修改副本，以 `--scenario` 指定。每个场景为一个 UTF-8 JSON 对象。产品限 `BTC-USDT` 现金现货和 `BTC-USDT-SWAP` 线性永续。金额、价格、数量、费率用十进制字符串，方向、杠杆、次数和毫秒延迟使用整数。每轮决策针对一个产品，持续使用同一个独立账户，跨轮保留持仓、未成交量与有效保护。

| 字段 | 含义与约束 |
| --- | --- |
| `format`、`label` | 固定值 `v5.replay/1` 及简短场景名。不接收连接、凭据或通知配置。 |
| `initial` | 现货现金 `cash` 与永续抵押品 `collateral` 分别以 USDT 计。合成规则为每张 `0.001` BTC、维持保证金率 `0.005`、杠杆 1 至 30。传入逐产品合成标记价 `marks`、单边费率 `fee_rate`、保护回执开关 `protection_enabled`。 |
| `execution` | `arrival_delay_ms` 和 `acknowledgment_ms` 表示到单与受理延迟。成交不能早于两者中较晚的时刻。 |
| `rounds` | 用 `close_time` 指定从早到晚的 UTC 整点，每小时最多一轮。必须显式提供 `instrument_id` 和合成市场截面参考价 `price`，有新增目标时提供 `stop_price`。每轮 `direction` 可为 1、0、−1，`demand` 是该产品目标总量，现货单位 BTC 且非负，永续为带符号张数。目标零表示退出。可用 `mode=hold` 保留仓位或 `mode=missing` 表示缺观点，二者均不会被当作退出信号。 |
| 可选逐轮字段 | `include_quote=false` 会阻止使用缺失报价的信号。合成行情、预测、风险和审批均独立留证。可逐轮设置 `revision_price`、`expected_return`、`expected_return_se`、`volatility`。后 3 个统计量为数值。 |
| `events` | 每项都有 `kind` 与 `at`。可填唯一的 `event_id`。同一时刻的多项市场事实应提供各不相同、可核实的整数 `sequence`，否则明确报歧义并停止。 |
| `actions` | `query` 查询原单，`cancel` 申请撤销仍活动的开仓单。传入 `at` 及 `order`。投递序号从 1 开始，未投递的订单没有虚构回报。 |
| 可选 `limits` | 只允许 [本地额度名单](../v5/replay/manifest.py) 中的参数，例如 `portfolio_budget`、`daily_budget`、`order_notional_limit`、`depth` 和 `max_orders`。实际额度、参数和版本写入本次运行清单。 |

逐轮时间安排以收盘 T 为锚点。T+4 秒可见本轮合成市场数据，T+8 秒交接观点及预测，T+9 秒核账，T+11 秒规划，T+12 秒审批，T+13 秒临发复核。脚本必须将撮合和补查安排在承诺的受理时刻之后。可用更晚版本的盘口表达撤走的流动性。

| 事件 | 证据及作用 |
| --- | --- |
| `quote` | 提供 `instrument_id`、`version`、`valid_until`、`bids`、`asks`。每档用价格和可用数量组成二元列表。买价递减、卖价递增，空列表表示该侧无深度。 |
| `match` | 按当前真实可见的合成深度尝试撮合，引用实际投递序号 `order`，也可以用唯一 `decision_id`（如 `D2`）引用本轮唯一委托。持续有效单可填 `quantity` 限制本次尝试的最大数量。不同委托共享已消耗后的剩余深度。 |
| `fill` | 使用单独给定的 `order`、`price`、`quantity` 交付合成成交，仍须校验委托限价、方向、最大滑点和剩余量。 |
| `canceled`、`expired` | 指定 `order` 确认终态。取消终态之前仍可成交，缺少撤单请求时不接受取消终态。 |
| `mark` | 单列产品与合成标记价 `price`。保护已触发时，须另有 `execution_price` 才会入账，可填 `quantity` 模拟部分执行。 |
| `funding` | 给定永续产品、结算标记价 `mark_price`、最终费率 `funding_rate`、间隔 `funding_interval_hours` 和来源版本 `version`。同产品同时刻只能有一个结算来源。 |

### 归档方向与独立合成执行

以下命令仅读已见开发切片。示例需要本地已有的发布库。使用本机已见 BTC 现货小时 CSV 时，替换 `--history` 的路径，文件格式见 [数据与研究](data.md)。

```powershell
python -B run.py replay --scenario examples/ema_spot.json --history ../quant-data-engine/research.sqlite3
```

[归档示例](../examples/ema_spot.json) 的四个决策小时是 2026-08-21 的 01 至 04 时 UTC。归档只决定现金现货 EMA 12 / 48 的做多或空仓方向。首个输入小时开盘为 2026-08-19 00 时，最后一个为 2026-08-21 02 时，共 51 根。T 时刻采用 T 前 1 毫秒可得、截至 T 前一小时收盘的 48 根小时线，防止把 T 后才发布的价格提前用于 T+6 秒的决策。归档不提供当时的实际盘口及交易规则。

场景含 `ema` 时，必须传入 `--history`，不能手填方向或观点类型。逐轮的正 `demand` 只表示做多时的合成目标。缺口或预热未完成保持无新决策。只有明确的零方向会目标清仓。CSV 采用 `delay_seconds` 的可见延迟假设，`allow_estimated` 控制是否采用估计时点，`confirmed_only` 指明无确认字段时的归档前提。发布库按来源的 `available_at` 和修订选择。以上例的 50000 USDT、盘口、标记价、预测、规则与费用全部是分开给出的合成假设，不能解释为历史可交易价格或真实收益。

读取前会登记开发区间，原始来源以只读方式进入本次 `archive.sqlite3`。原文件指纹、切片范围、来源、版本与中央登记的方向序列分别见 `manifest.json`、`archive-source.json` 和 `archive-signals.json`。逐轮窗口与缺口见 `rounds.json` 及 M03 的 `history` 事件。

### 检查点及权限

首笔成交所在的市场事件完整落账后，模拟端和账本先进行一次独立对账。首笔成交与同一市场事件内的其余档位不可拆开。停止点保存于 `pause.json`，包括交易游标、原始数据库和输入摘要。续播只消费一次，拒绝链接、篡改、身份不符、旧代码、事件队列位置错误或已消费的检查点。纯 `replay` 模式通过检查点验证、再次独立核账和保护检查后，才能对未来新小时重新审批。不会重发旧意图、恢复旧审批或解除已有冻结。纸面模式重启只跟踪既有事实，不自动恢复新单权限。

### 独立研究报告

```powershell
python -B run.py study --output runs/study-01
python -B run.py report runs/study-01
```

第一条命令生成合成开发研究和本地 `study.html`。第二条命令从冻结结果复核并生成相同的研究页，内容相同不改写。使用本机已有 Freqtrade 解释器的 `study --freqtrade-python` 和后补 `compare` 用法见 [现货工程对照](data.md)。补做对照后在同目录另存 `study-compared.html`。补做中断且冻结结果仍可核验时，另存 `study-comparison-error.html`。不覆盖旧研究页或同名用户文件。未调用、对照中断、旧记录缺少中央副本、无成交和发现差异分别显示不同状态。

报告只读复核中央研究登记簿、6 个冻结产物、原生输入及试验身份，按 F02 和 F03 展示可得时点与来源延迟。完整样本计算净值、相对买入持有差额及回撤，长样本仅在绘图时按时间分组保留高低点，逐笔成交折叠显示。工程对照列出原生钱包与统一计费口径的差异。研究页面与模拟交易看板互不替代。未见终审样本未测试，研究收益与账户授权分开判定。

## 交付给 M09 的读接口

M09 在最终文件生成后由 `v5.monitor.build_dashboard(directory: Path)` 调用。目录内 JSON 是 UTF-8。事件时刻为 UTC，金额与数量是十进制字符串。名为 SHA-256 的字段仅供完整性比较，不是身份签名或授权。

**manifest.json** 的必备项为 `version="5.0.0"`、`environment="offline"`、`account_id="sim-A"`、`run_id`、`mode`、`fault`、`code_commit`（源码清单内容指纹）、`config_hash`、`input_fingerprint`、`scenario`、`limits`、`venue_manifest_id`。输入指纹由 `{"scenario":scenario,"mode":mode,"fault":fault,"limits":limits}` 计算。各 JSON 文件的哈希另见 `integrity.json` 的 `files` 映射，值为实际文件字节的 SHA-256 十六进制小写。仅对已完成的运行生成完整性清单，不将看板或监控侧文件加入该清单。

**events.jsonl** 每行是一条 JSON 对象。固定字段为 `environment, account_id, run_id, input_fingerprint, source, event_id, version, at, kind, decision_id, body, previous_hash, fingerprint`。source 为 M01 到 M08；version 为 5.0.0；event_id 形如 R000001，严格递增从 1 开始；无策略归属时 decision_id 为 null。第一条 previous_hash 为 64 个 0，其余为前行 fingerprint。计算 fingerprint 时只移除该行自身的 fingerprint 字段，余下对象用 `json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)` 输出，按 UTF-8 编码后取 SHA-256 十六进制小写。输入指纹同算法。每项数据的真实成功时间以事件及其业务对象为准。关联不到当前运行及指纹时不可拼接。

| 来源和 kind | body 中的内容 |
| --- | --- |
| M08 start / restart / finish | 初始状态、检查点、结束状态，各自另有身份链。 |
| M01 source | 该时点输入的 raw_ids、basis 和 instrument_id。 |
| M02 market | market、features、spec、fee、risk 以及包含可得证据的 manifest。 |
| M03 signal | signal、forecast、status、reasons。 |
| M03 history | 仅归档回放。逐时可见的 EMA 窗口、来源版本、缺失小时、方向及输入摘要。 |
| M04 plan | snapshot、target、intents、status、reasons、calculations。 |
| M05 review | 独立 RiskDecision，含 action、reasons、risk_state。 |
| M08 heartbeat | heartbeat_ok、heartbeat_at、clock_skew_ms、writer_ok、audit_ok。合成监督输入，非真实通知。 |
| M06 submission / cancel / query | submission 含 sent、results 和 reasons。撤单、查询记录客户号及结果。 |
| M08 market_event | 独立脚本事件，含种类、原事件号与回报。 |
| M06 report | update、fills、protection。只对已交付的真实模拟回报留证，重复回报显式标明 duplicate。 |
| M06 protection_fill | 已生效保护被触发后的 fill 和剩余 protection。 |
| M07 accounting | 处理结果、实际 contracts、btc、cash、collateral、protection、open_orders、locks。 |
| M07 reconciliation | status、account、differences、reconciliation_id。matched 不能解冻。 |

**summary.json** 包含 `environment,account_id,run_id,version,input_fingerprint,mode,fault,status,at,round_count,send_calls,cancel_calls,query_calls,fill_count,cash,collateral,btc,contracts,fees,funding,equity,protection,open_orders,locks,reconciliation_status,differences,last_event_hash`。status 为 `completed` 表示已走完本次实验，是否安全另看身份、数据、审批、冻结和对账。protection、open_orders、locks、differences 是列表，缺失净值为 null，fees 为正的 USDT 支出总额，funding 为带符号的 USDT 现金流。最后一条事件的 fingerprint 写入 last_event_hash。

**明细文件**　`rounds.json` 是列表，按轮保存 decision_id、close_time、inputs、account、plan、review、submission。未执行动作填 null 并保留原因。`state.json`、`external.json` 各为 M07 本地状态和此次核对用的独立模拟快照。`fills.json`、`ledger.json`、`equity.json` 为逐笔成交、分录及按时点的净值列表。`backtest.json` 为 v1.0 BacktestResult。独立模拟器原始快照另见 `venue.json`，可用于复核故障注入前后的差异。交易库和数据库分别为 `trading.sqlite3`、`market.sqlite3`。

## 独立模拟端

`v5.replay.SimulatedVenue` 只依据本端接收的请求和输入事件更新独立账户。与 M06 的交接见 [交易核心接口](trading.md)。第 08 章分两次下发成交，撤单受理不会提前释放余量。发送回执超时仅允许查询原号。查询返回原订单整段历史，不能把累计成交量重复记账。模拟端不会从交易账本复制余额，亦不读取验收预期。

- `send_order(request)` 先验身份、作用域、客户号和完整请求，返回受理或拒单。重复相同请求仅返回进度。若回执丢失抛出 TimeoutError，已记录的独立订单保留。
- `cancel_order(ref)` 只受理撤销，明确终态另交付。`query_order(ref)` 按原号补查。`read_account(as_of)` 取完整模拟账户副本，包括逐笔成交、费用、保护、结算和期末保证金。
- `advance_until(at)` 按可靠时序推进，逐条返回已发生的市场事件。不能倒拨市场时间。相同时刻没有可靠先后证据时抛出 AmbiguousEvents，保留原事件，不把数组顺序当作市场先后。
- `checkpoint(path)` 发布不可覆盖的检查点。恢复需 `SimulatedVenue.restore(path,account_id=...,run_id=...,manifest_id=...)`。采用确定性脚本，不抽样，无随机状态。检查点中保留订单、剩余队列、游标、剩余深度、保护、资金费和输入版本。

**计价**　现货按 BTC、永续按整张计算。合成永续按逐仓、开仓加权均价、减仓比例结转。资金费现金流为带方向名义金额乘最终费率后取负。成本分解用成交侧报价、到单时中间价和计划参考价，按买正卖负的 BTC 数量乘价差。价差和偏离不二次扣款。没有盘口证据的分项为 null。现货保护也使用单列的合成标记价，不能拿成交价替代。保护已触发时，需要独立成交价格才能入账。未接交易所强平模型、真实排队和实盘保护，不能据此批准任何账户。

**核验**　在 PowerShell 执行 `python -B -m pytest -q -p no:cacheprovider tests -k replay`。独立模拟器、跨模块回放、归档、桌面入口和研究报告各有专项用例。启动测试只用 `--no-open`，系统打开操作仅由测试替身验证。
