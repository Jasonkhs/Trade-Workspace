# Backtest

项目根下的 `data/YYYY-MM-DD/` 按上海日期存放标准化 OHLCV、资金费、产品审计和回测报告；`results/` 保留为空的兼容目录。当前引擎为 bar-based 基线，不模拟完整订单簿撮合。

## okx_market_data.py

无认证 OKX V5 公共行情客户端：`fetch_history_candles`（已完成 K 线，[start, end) 半开区间，升序 OHLCV）与 `fetch_funding_rate_history`（保留 fundingTime/fundingRate/realizedRate/method，不做缺失期填 0、不假设固定结算周期）。含分页（after 游标）、code/行格式校验与限速重试。`history-candles` 与 funding history 每页最多 100 条；短页会继续翻页直到耗尽或到达请求起点，游标停滞会报错。未完成 K 线会被丢弃，冲突重复记录和其他格式错误会使请求失败。

从 `okx_quant_v2_refactor` 目录下载配置中的标的，默认近 730 天，清洗每根已确认 bar、拒绝缺口并生成精确交集面板：

```bash
python -m backtest.fetch_market_data --days 730
```

文件默认写入 `data/YYYY-MM-DD/okx_1H/`。每标的 OHLCV、`aligned_1H.csv` 和 provenance 元数据分别保存；可用 `--include-funding --funding-days 90` 另存最近资金费结算事件。资金费原始记录单独保存，因为 OKX funding history 的 API 窗口短于 candles，不能把未覆盖时段当作零费率。严格时间戳对齐不填充、不插值；任何缺 bar 都会中止生成组合面板。下载器核对请求窗口内应有的首根和末根已完成 K 线；每个 CSV 写入临时文件后回读校验并计算 SHA-256，所有文件验证完成才提交，失败会回滚旧文件。元数据包含每个产物的文件名、行数、列和哈希；重跑成功后会清理上一份清单中已不再生成的旧文件。

`aligned_1H.csv` 是多标的长表（每个时间戳每个品种一行），供组合分析使用，不能作为单标的 `run_backtest` 输入；单标的 CSV 可以直接回测。原始资金费 CSV 也不能直接作为 `--funding-rate-col` 输入。研究代码可用 `align_funding_events_to_bars(bars, funding)` 将 `realizedRate` 按 `fundingTime` 精确映射到同时间开盘的 K 线：首末结算事件之间的非结算 bar 为 0，覆盖区间外保留 NaN，须先裁剪到有覆盖的时间段。结算时间晚于最后一根已确认 K 线时保持未应用，不会挪到前一根 bar。
