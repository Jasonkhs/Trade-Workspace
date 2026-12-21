# M01–M03 离线数据和策略接口

## 两轮回放

在 v5.0 根目录执行下列 Python 代码。示例会新建数据文件，只能指定隔离的运行目录。重复相同输入可复用原有发布，修改已冻结的原始行会触发冲突。不同实验使用独立目录。

```python
from pathlib import Path
from v5.data import DataEngine
from v5.strategy import scenario_round

db = Path("runs/example/market.sqlite3")
db.parent.mkdir(parents=True, exist_ok=True)
first = scenario_round(db, "2026-01-01T07:00:00Z")
second = scenario_round(db, "2026-01-01T08:00:00Z")
assert first["status"] == "TARGET"
assert second["market"]["mark_price"] == "50000"
```

`scenario_round(db, close_time, *, instrument_id="BTC-USDT-SWAP", price="50000", stop_price="49000", direction=1, revision_price=None, fee_rate="0.001", include_quote=True, mode="target", expected_return=0.002, expected_return_se=0.001, volatility=0.01, history=None)`。

- 参数 close_time 是带时区的 UTC 小时收盘时刻。price、stop_price、fee_rate、revision_price 传十进制字符串。direction 为 1、0、−1。mode 为 target、hold 或 missing，显式零目标仅在 target 模式表达。需要做空时传入更高的止损价。现货及永续产品标识分别为 BTC-USDT 和 BTC-USDT-SWAP。传入 revision_price 时，额外发布收盘后 30 秒可得的修订，首轮仍在收盘后 10 秒截止。数量需求与最终结算独立传入模拟端。
- 返回 JSON 对象，键 status 是 TARGET、HOLD 或 NO_NEW_DECISION，reasons 是原因列表。market、features、spec、fee、risk、signal、forecast 分别为第 07 章各单个 v1.0 对象。signal 在保持或缺证时为 None。manifest 提供输入版本、指纹、原始引用与时间。id 为冻结信号序列条目的标识，cutoff 为本轮信息截止。组合输入需显式按产品顺序组装。
- 预置报价、数量规则、费率、波动、收益均值和标准误仅供第 08 章隔离演练，均标记来源。没有推断实际成交价、风险额度或账户授权。合成时钟为收盘后 1/2/3/4 秒接收、入库、校验和发布，5/6 秒生成市场、特征、风险，7/8 秒交付观点与预测。动态对象 60 秒失效。
- `DataEngine(db).get_bars(["BTC-USDT-SWAP"], "1h", start, end, as_of)` 返回按开盘刻度 [start, end) 的已发布小时线列表。每条含 open_time、close_time、revision_seq、available_at、close 及 version_id。读取时点使用相同 UTC 约定。
- 风险、预测和信号均以第 07 章指定字段交付，价格与金额为字符串，统计量为小数数值。产品顺序见 instrument_ids，期限为 1h。账户、策略数量需求和保护回执不从价格推断。
- 可选的 `history` 由 `v5.strategy.history_view(bars, as_of, fast=12, slow=48)` 生成。它只用截止时点前已发布的现货终值，保留 48 个版本引用或缺失时刻。传入 `scenario_round` 时要用同一个方向。缺历史时传 `direction=None, mode="missing"`。信号引用 `source_versions.ema_history`，校验时对比策略版本、历史内容指纹、方向和可得时点。归档生成观点后，模拟报价与实际成交仍各自留证。参见[本地回放](replay.md)。

## 读取已见的 BTC 开发数据

以下命令只读上一级工作区的历史 BTC 现货切片。在新的运行目录写入隔离数据库、研究立项、数据核对、三组候选参数、逐小时信号、滚动验证和费用压力。重复操作请更换输出目录，保留上一次记录。所有时点均为 UTC，结束时间不包含在内。

```powershell
python -B run.py study --source ../quant-data-engine/research.sqlite3 --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --output runs/spot-study-01
```

在未指定独立引擎时，对照结论应为 `not_run`。需要可选的第二套成交核算时，使用已安装 Freqtrade 2026.4 的 Python。该适配器沿用旧版固定交易规格和本地策略替身，只交给原生引擎小时开盘、最高、最低、收盘、数量与冻结方向。外部端点、配置和凭据均不参与。以下路径以当前工作站为例。

```powershell
python -B run.py study --source ../quant-data-engine/research.sqlite3 --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --output runs/spot-study-ft --freqtrade-python "C:/Users/jason/AppData/Local/Programs/Python/Python312/python.exe"
```

首次研究未做独立对照时，可以单独复用冻结产物。以下命令使用前面未传 `--freqtrade-python` 的目录。

```powershell
python -B run.py compare runs/spot-study-01 --freqtrade-python "C:/Users/jason/AppData/Local/Programs/Python/Python312/python.exe"
```

补跑会写入 `comparison.json`，不会修改立项、候选、已冻结信号或原 F03。对照内容含本轮 `run_id`、冻结指纹 `frozen_hash` 和逐笔明细，在中央登记簿留相同副本。已有本地对照时拒绝覆盖。目录移位或写入中断后仅缺本地文件时，按冻结清单核对原输入，再恢复已登记的唯一副本。旧版未登记的本地结果不能用于只读报告。

```python
import json
from pathlib import Path
from v5.strategy import ResearchRegistry

directory = Path("runs/spot-study-01")
frozen = json.loads((directory / "frozen.json").read_bytes())
registry = ResearchRegistry(read_only=True)
verified = registry.export_comparison(frozen["run_id"], expected_hash=frozen["fingerprint"])
assert verified is not None and verified == json.loads((directory / "comparison.json").read_bytes())
```

同一切片应读取 168 根 BTC 现货小时线。每根使用归档设定的收盘后 60 秒可得到假设。任何明细缺失、未发布或非连续都停止本次研究，不将跳过的时段按零收益处理。若换为已见 CSV，要求 ts 为 UTC 毫秒，列为 ts、open、high、low、close、volume，可带 confirm 和 instId。默认将未提供 confirm 的已见历史归档按整根终值作演练假设，不能据此证明过去接收时间。只能提供完整文件都属于开发范围的归档。省略 source 则使用 720 根合成现货价格。独立成交核算的匹配只适用于做多或空仓的 BTC 现货，永续、杠杆、强平和盘口排队不在此结论内。

## 研究证据与复核

### 可得时间

F02、F03 和 report.json 使用同一份 `availability`。其中 counts 和 ratios 分列 observed、estimated、unknown，分母为本次开发切片导入的记录数，含同事实的不同修订。sources 按来源列出数量、比例、延迟模型与收盘至可得的最小和最大秒数。decision_delay_seconds 是每次研究决策等待的秒数。模型另有自己的可得时间，决策时尚未发布的修订仍不能使用。

开发演练显式允许估计时点，不允许未知时点。已发布库读取的是所选时段内有可得证据的行，不能从导入后 unknown 为零推断源库没有其余未发布行。2026-08-19 至 26 的已见 BTC 现货样例中，168 条均为收盘后 60 秒可得的估计，估计比例为 100%。合成样例的 observed 仅表示模拟时钟内的接收、入库、校验和发布时间。两个样例都不能证明当时的真实接收延迟。

### 版本与对照

研究启动及冻结时核对 `v5/data` 和 `v5/strategy` 的 Python 文件。重新对照前再次比较源码、候选、输入文件和配置。任何代码变更都需重新建立研究版本，无法把原比较结论用于新实现。已登记的历史结果可按原版本复核。对照失败单独保留 comparison_error.json，后续失败追加带唯一编号的记录。

隔离端独立提取实际交给回测器的 UTC 毫秒、双精度 OHLCV、整数方向、产品、周期和费率，计算 `input_hash`。另从实际初始化配置、精度和引擎版本生成 `native_config_hash`，再计算适配脚本自身的 `adapter_sha256`。比较端核对上述三个返回值与冻结预期，缺少回执或消费了另一组输入都会拒绝登记结果。通过输入核验后仍须逐笔核对成交和钱包。

### 输出文件

- F01.json 是固定假设、候选、预算、时段与成本。F02.json 保存源指纹、切片、版本、可得依据和逐时覆盖。F03.json 汇总工程对照、成交笔数和权限边界。源库永远用只读连接，输出数据库 market.sqlite3 只接纳新建或 v5 数据库。
- trials.json 列出固定的 12/48、6/36、18/48 三对小时指数均线。每个小时重新使用末尾慢线长度的窗口，首个价格为初始值，平滑系数为 2/(跨度+1)。快线严格高于慢线时持有，其余空仓。预热期间保持初始空仓。主方案事先固定为 12/48，其余只作邻域比较。不得按验证结果事后挑选最佳。
- report.json 给出三段前移验证、标签排除、持有比例、换手、收益、正值口径的最大回撤、手续费加倍、延迟增加一小时与每小时只允许换手 25% 的合成压力。薄成交可能留下未平仓数量，单独检查 unclosed_position。缺少当时可得的真实盘口时不判定真实容量。比较仅有持有或空仓两个动作，现金基准为零，另报买入持有差额。
- signals.json 保存冻结时刻、方向、所用修订和缺证原因。先经过收盘和发布延迟，最早在下一个可行开盘执行。replay.csv 的 signal 已延迟到执行前一根，前两根和末三根按预设规则清空。原生交易按撮合币量扣费，统一口径用前一时点仓位乘开盘涨幅、再扣本时点换手比例乘费率。comparison.json 留原生净值差、统一口径误差、钱包差和逐笔时间、方向、数量、价格、费用。统一净值绝对容差 1e-8，钱包按每笔成交 1e-8 USDT 计舍入容差。无交易为 no_trades，错单为 mismatch，首处差异见 first_difference。
- frozen.json 与独立于输出目录的 runs/research-registry.sqlite3 共存。不能仅移动文件重新申请终审。登记簿保留每次失败和已见时段。真实终审关闭，模拟复核也要在读取前按产品、重叠时段、复核人、冻结指纹和当次授权核查。中央索引防止同一部署误用，不提供跨机器共享、身份认证或防恶意删除。若只需补跑独立对照，可调用 `v5.strategy.study.compare_study(output, ft_python=...)`，只接收已有冻结且尚无 comparison.json 的目录。

## 分层数据与检查

```python
from v5.data import DataEngine, SPOT, PERP
from v5.data.adapters import read_published

start = "2026-08-19T00:00:00Z"
end = "2026-08-26T00:00:00Z"
cutoff = "2026-08-26T00:01:00Z"
source = read_published(
    "../quant-data-engine/research.sqlite3", ids=[SPOT, PERP],
    start=start, end=end, as_of=cutoff, allow_estimated=True,
)
engine = DataEngine("development-only.sqlite3", allow_estimated=True)
receipt = engine.ingest(source)
risk = engine.get_risk_snapshot([SPOT, PERP], 48, cutoff)
assert risk["risk"]["effective_sample_size"] == 48
```

首次导入上述开发切片应有 336 条记录。先用 `stage` 确认原始内容落盘，再由 `publish` 事务生成标准修订和发布序号，最后 `acknowledge` 推进本地游标。`ingest` 连续执行三步。需要断点时传 stream 与 cursor，ack=False 保留待确认位置。通过 read_batch、raw 和 issues 追溯原文、冲突两侧和重读位置。估计和未知时点默认不能进入决策。估计开关还须在来源读取、数据库读取两处都允许。单一产品同一事实出现多来源时先隔离。盘口支持快照、完整一档尺寸更新、未变心跳与有依据的序号重置，不支持从 K 线复原深度。

同一来源、同一生命周期的终值如果有明确的更高修订 `quality_status="invalid"`，且可得时点符合当前读取政策，该修订按 `revoked` 控制事件发布。先按截止时间和来源选择最高修订，再判断有效性。该修订可见后，get_bars 不再回退到旧线，引用它的特征、风险窗口和均线会停止生成新决策。可用更高有效修订恢复。旧时点以及封存的快照不变。普通未收盘线、缺值、部分更新或可得时点未知的记录只留档，不能冒充撤销。流式读取 `iter_market_events` 时也必须识别显式作废事件。

按 R3 第 1.2 节与 G1，作废事件和价格适用同一时点证据标准。假设终值 rev1 有完整接收记录，归档 rev2 明确作废，来源只有 10:00:30 的估计发布时间。严格模式在 10:00:40 仍重建当时能实录的 rev1。显式开启估计的开发研究从 10:00:30 起停用它。若随后收到完整实录的 rev3 作废，实际发布时间为 10:00:54，严格模式从此刻起也停用该线。没有可得时间的记录不能决定任一历史视图的撤回时点。

严格回放可重建旧值，并不证明它仍适合新的数据放行。发现仅有估计时间的作废线索，应隔离涉及的区间、暂停沿用研究结论，在 F02 记录线索并核实来源。取得可追溯的实录作废或有效更正后，保留原版本并以新修订重新发布，重算受影响快照和依赖项，再独立核验 G1。本系统只做离线演练，不自动批准数据或账户。

| F10 生产与消费 | 输入和证据 | 不满足时 |
| --- | --- | --- |
| M01 → M02 | 原始批次、指纹、收发记录、修订、来源与顺序。读取旧库的 bar 或 funding_settlement，行情量为 BTC 或张 | 重复只确认，冲突留档，盘口断点等新快照 |
| M02 → M03 | get_market_snapshot、get_features 返回 items、snapshot_ids 和 reasons。get_snapshot 按可得时间核验，affected_snapshots 可回查依赖 | 关键报价缺失或过期、相邻收盘不完整时禁用对应路径 |
| M02 → M04 / M05 | get_instrument_specs 与 get_fee_schedules 分离 valid_at 与 known_at，get_risk_snapshot 检查共同收益、顺序和期限 | 规则冲突或未知、晚发布、估计样本不足、矩阵不合格时拒绝新增 |
| M03 → M04 / M08 | 给定信号或窗口均线，estimate 只看同时已结束和已发布的同方向标签。固定连续块有放回重采样，以均值的样本标准差作为误差 | 无观点、保持和明确目标零分开。缺误差不生成合格预测。合成风险与预测只用于第 08 章 |
| M02 / M08 → M07 | get_funding_history 保留独立原单，funding_source 要求数据库与脚本二选一。预计费率不入账 | 双源、冲突修订拒绝。账本仍须核对独立实际收支 |

风险协方差仅用同步可得的相邻小时收盘简单收益，分母为共同有效样本数减一。BTC 首版至多两条腿，在非负方差之外核对相关系数绝对值不超过一。尾部损失为等权重组合最差概率段的平均正损失比例，分位点跨样本时只取相应概率质量。它不能替代 M05 的账户组合限额。

### 验证

在项目目录运行以下命令。测试只使用隔离副本，独立成交引擎的错误分支使用记录下来的两组成交验证。实际引擎调用须使用上面的可选命令。

```powershell
python -B -m pytest -q -p no:cacheprovider tests/test_data_sources.py tests/test_data_engine.py tests/test_data_revocation.py tests/test_strategy_signals.py tests/test_strategy_registry.py tests/test_strategy_study.py
```

参考 [Python SQLite 只读连接](https://docs.python.org/3/library/sqlite3.html#how-to-work-with-sqlite-uris)、[Freqtrade 2026.4 回测](https://www.freqtrade.io/en/2026.4/backtesting/) 和 [前视检查的适用范围](https://www.freqtrade.io/en/stable/lookahead-analysis/)。
