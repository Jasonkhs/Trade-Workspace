# 2026-11-17 策略验证

本目录使用 `../spot_1200d_1H/` 的四个 OKX 现货、28,799 根连续小时 K 线。数据清单和每个 CSV 的 SHA-256 均由报告程序核对。

预先声明三个规则并保持固定执行假设：

1. `ema`：EMA 12/48 多头，作为旧策略基线。
2. `daily_regime`：EMA 12/48 多头，且上一完整 UTC 日收盘高于此前 200 日收盘均线。
3. `daily_regime_only`：仅上一完整 UTC 日收盘高于此前 200 日均线。

每根 K 线收盘生成信号、下一根开盘执行。手续费每边 0.05%，滑点每边 0.02%。BTC 另沿用已定义的 Ahr999 多头门禁。前 60% 数据估计仓位，取缩减半凯利、止损假设风险预算、单标的上限及杠杆上限的最小值并冻结；后 40% 为留出期。另做 40/60/80% 扩展训练窗、各 20% 不重叠评估。报告包含实际约束项、双倍成本、移除单资产、七日区块自助法区间、逐资产敞口与换手。旧基线四个标的的实际约束项均为风险预算，而非半凯利。

趋势动机参见 [AQR 的时间序列动量研究](https://www.aqr.com/Insights/Research/Journal-Article/Time-Series-Momentum)。该研究覆盖多类期货，并未验证这里的加密现货组合或 200 日阈值；本目录的阈值是固定研究假设。

旧留出期已在前次研究中查看，因此新规则在同一历史段的结果是**探索性**，不能作为独立实盘准入。扩展窗评估也复用同一数据。四个标的按当前仍上市的主要资产选取，未重建历史可交易资产池，存在幸存者偏差。无订单簿、部分成交、市场冲击和末端平仓成本的模拟；所谓 2% 止损距离只用于仓位上限，bar 回测未模拟止损成交。

复现命令（在 `okx_quant_v2_refactor` 目录运行）：

```powershell
python -m backtest.long_history_spot_report --data-dir data/2026-11-17/spot_1200d_1H --strategy ema --output data/2026-11-17/strategy_validation/ema_baseline.json
python -m backtest.long_history_spot_report --data-dir data/2026-11-17/spot_1200d_1H --strategy daily_regime --output data/2026-11-17/strategy_validation/daily_regime.json
python -m backtest.long_history_spot_report --data-dir data/2026-11-17/spot_1200d_1H --strategy daily_regime_only --output data/2026-11-17/strategy_validation/daily_regime_only.json
```
