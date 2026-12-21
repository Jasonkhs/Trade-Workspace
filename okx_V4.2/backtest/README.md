# Backtest

## 离线研究与双引擎对照

在 PowerShell 7 进入 `D:\Work\Trade\okx_V4.2`。使用相邻 `okx_V4\.venv` 和本机独立安装的 Freqtrade 2026.4。脚本通过 `freqtrade.exe` 定位第二个 Python，也可以用 `-FreqtradePython` 显式指定。只读本地行情，无交易账户、密钥和网络请求。研究与复核分工见[研究任务书](STUDY_PROMPT.md)。

默认命令使用已经见过的 BTC 现货小时数据。每次在 `reports/studies` 下新建一个时间戳目录，不覆盖旧实验。

```powershell
.\Compare-Study.ps1
```

若要使用已有的 200 日均线过滤逻辑，另开一次研究。两次试验都计入研究历史。

```powershell
.\Compare-Study.ps1 -Strategy daily_regime
```

也可以传入 `-Csv` 自备开发文件、`-RunDir` 新目录和 `-Fee` 单边费率。CSV 需要 UTC 毫秒时间戳 ts 和 open、high、low、close、volume，严格连续的小时线。输入文件无币种字段，请先确认来源为 BTC/USDT 现货。EMA 至少 30 天，daily_regime 至少 730 天；历史很短或缺少交易时可能没有可评分的候选。

### 读结果

- `trials.json` 记录六组快慢均线参数及每组的三次滚动验证。每折独立从空仓开始，分数为验证日夏普减去训练到验证正向落差的一半，按三折中位数选参。每个策略单独搜索，不跨策略自动择优。
- `report.json` 的 replay 是整个输入期的回放。开发报告的 validation 是三段参与选参的验证收益拼接。两者都不能视为未见数据成绩。cost_x2 和 delay_plus_one_hour 分别重跑双倍费用与额外延迟一小时。日收益按 UTC 每天最后一根开盘净值计算，含首尾不足一天。夏普年化使用 √365，回撤用负数表示。DSR 按当轮候选日夏普离散度估计多次搜索的影响，假设试验独立，不能覆盖多轮试错。区块重采样区间描述固定样本的不确定性。
- `frozen.json` 保存策略、参数、开发数据位置与摘要、核心源文件和产物摘要。请保留原始数据、研究目录和同级 `.study.sqlite3`。代码或数据改动后该版本不能进入终审。
- `replay.csv` 保存目标信号、实际持仓、成本和净值。收盘发出信号，下一根开盘成交。每个回放窗口前两根和最后三根目标为零，保证收尾平仓。只支持全额做多或空仓，默认单边手续费 0.06%，无滑点和资金费。不能外推至永续、杠杆、组合或真实流动性。
- `comparison.json` 保存 Freqtrade 逐笔成交和判定。两边共享冻结信号，第二引擎独立撮合，使用本地现货规格替代交易所连接。先看 verdict 和 checks，再看原生收益差 raw_return_gap。自研引擎按每期初资金扣换手费，Freqtrade 按实际币量和成交金额扣费。matched 表示持仓时点、价格、费率、独立钱包核账和按自研定义重建的净值通过检查，净值绝对容差 1e-8。它不能验证信号假设或证明盈利。无交易和不匹配均返回失败。

若研究已成功但尚未生成对照报告，仅重试对照。将示例路径换成已有研究目录；终审的对照目录为其 final 子目录。

```powershell
.\Compare-Study.ps1 -CompareOnly -RunDir .\reports\studies\示例目录
```

### 独立终审

仅在候选已冻结且提供了独立的新数据时使用。以下命令将登记并占用该测试区间。测试 CSV 至少十天，必须从开发最后一根的下一小时开始。指标预热沿用开发数据，账户从空仓开始。结果保存在原目录下的 final 子目录。

```powershell
.\Compare-Study.ps1 -Final -RunDir .\reports\studies\示例目录 -Csv .\后续未见数据.csv
```

同一父目录下登记开发和测试区间。已登记终审不可重复，执行中断也保留占用。该机制用于本地防误用，不能限制其他目录、机器或有权修改文件的人。终审数据应独立保管。对照工具未安装时可单独用项目 Python 运行 `-m backtest.study develop --csv 开发文件 --run-dir 新目录`，之后再接入对照。

项目根下的 `data/YYYY-MM-DD/` 按上海日期存放标准化 OHLCV、资金费、产品审计和回测报告；`results/` 保留为空的兼容目录。当前引擎为 bar-based 基线，不模拟完整订单簿撮合。

## 固定候选因子筛查

`factor_screen.py` 对现有十个 1H 因子以及研究专用的 RSI 反转、低 ATR 比例因子做时间切分筛查。所有方向事先固定；信号在 K 线收盘后形成，收益标签为下一根开盘到持有期末开盘；每隔 `horizon+1` 根抽样一次，训练标签不跨越训练边界。报告给出训练/验证 RankIC、有效事件数，以及扣双边手续费和滑点后的平均事件收益。新增两因子不会进入既有策略权重或 Demo 下单。

```powershell
py -B -m backtest.factor_screen data/2026-11-17/crypto_1200d_1H/BTC-USDT-SWAP_1H.csv --train-end 2025-01-01 --valid-end 2026-01-01
```

本命令仅研究单标的时间序列，不是四标的截面因子检验；不含资金费、市场冲击、挂单排队和完整订单生命周期。必须保留逐项试验数和拒绝结果，不能反复查看验证期来调方向或阈值。`execution/factor_order_plan.py` 是纯决策闸门：研究准入、风险准入、独立校准的方向收益和保守资金费上界齐备后，才会返回开仓意图；反向信号先返回平仓意图，实际数量、最小张数、保护性止损和状态核验仍归现有 OMS。

## okx_market_data.py

无认证 OKX V5 公共行情客户端：`fetch_history_candles`（已完成 K 线，[start, end) 半开区间，升序 OHLCV）与 `fetch_funding_rate_history`（保留 fundingTime/fundingRate/realizedRate/method，不做缺失期填 0、不假设固定结算周期）。含分页（after 游标）、code/行格式校验与限速重试。`history-candles` 与 funding history 每页最多 100 条；短页会继续翻页直到耗尽或到达请求起点，游标停滞会报错。未完成 K 线会被丢弃，冲突重复记录和其他格式错误会使请求失败。

从 `okx_quant_v2_refactor` 目录下载配置中的标的，默认近 730 天，清洗每根已确认 bar、拒绝缺口并生成精确交集面板：

```bash
python -m backtest.fetch_market_data --days 730
```

文件默认写入 `data/YYYY-MM-DD/okx_1H/`。每标的 OHLCV、`aligned_1H.csv` 和 provenance 元数据分别保存；可用 `--include-funding --funding-days 90` 另存最近资金费结算事件。资金费原始记录单独保存，因为 OKX funding history 的 API 窗口短于 candles，不能把未覆盖时段当作零费率。严格时间戳对齐不填充、不插值；任何缺 bar 都会中止生成组合面板。下载器核对请求窗口内应有的首根和末根已完成 K 线；每个 CSV 写入临时文件后回读校验并计算 SHA-256，所有文件验证完成才提交，失败会回滚旧文件。元数据包含每个产物的文件名、行数、列和哈希；重跑成功后会清理上一份清单中已不再生成的旧文件。

下载器同时生成 `prepared_1H.csv`（多标的长表）和 `prepared_<instId>_1H.csv`（单标的研究/回测输入）。两者保留原始 `open/high/low/close/volume`，并增加 `open_rel_prev_close`、`high_rel_prev_close`、`low_rel_prev_close`、`close_rel_prev_close`、`log_volume_change`。前四列是本根价格除以上一根收盘价再减 1；末列是本根与上一根 `log1p(volume)` 之差。所有特征只用当前和过去数据，没有全样本拟合；共同首根因缺少前收盘而整体剔除，准备后的字段完整、有限且跨标的对齐。原始价格仍用于按真实单位回测与下单。

精确重复 K 线去重；同一时间不同报价、必需字段缺失、无效 OHLC 或中间缺 K 线会报错并停止发布，避免静默删行后把断续样本误当连续样本。各标的共同时间窗以外的 K 线仅从对齐面板剔除，单标的原始 CSV 仍保留。处理规则、删除的预热时间点数和每个产物的哈希写入 `metadata_1H.json`。`prepared_<instId>_1H.csv` 可由 `load_ohlcv_csv` 直接读取；`prepared_1H.csv` 需要按 `instId` 分组，不能直接传给单标的回测入口。资金费仍为单独的结算事件文件，不做缺失填零或统计归一化。

`aligned_1H.csv` 是多标的长表（每个时间戳每个品种一行），供组合分析使用，不能作为单标的 `run_backtest` 输入；单标的 CSV 可以直接回测。原始资金费 CSV 也不能直接作为 `--funding-rate-col` 输入。研究代码可用 `align_funding_events_to_bars(bars, funding)` 将 `realizedRate` 按 `fundingTime` 精确映射到同时间开盘的 K 线：首末结算事件之间的非结算 bar 为 0，覆盖区间外保留 NaN，须先裁剪到有覆盖的时间段。结算时间晚于最后一根已确认 K 线时保持未应用，不会挪到前一根 bar。
