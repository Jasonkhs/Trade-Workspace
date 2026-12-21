# Backtest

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
