# 技术指标库与调用迁移

## 目标

在现有 `indicators/` 下建立可复用的 `technical/` 子目录，统一常见趋势、动量、波动率、成交量指标。用户明确本轮覆盖**现有策略与回测**，暂不改监控和执行模块。先保持既有策略和回测输出等价，再按调用关系迁移重复计算。指标值只使用当前及历史 K 线。

## 边界

- 不修改交易接口、风控阈值、信号执行时点或既有公共函数签名。
- 新函数仅依赖现有 pandas/numpy；热身期与缺失值语义写明并测试。
- 新增指标不自动加入策略或触发订单。调用方迁移须有原结果对比。

## 分工与验收

- [x] DeepSeek Implementer：新建 `indicators/technical/` 与专属单测。
- [x] GPT Architect：梳理迁移调用关系。先迁移尾随 SMA，再分别适配 `ema_pair`（完整预热）和因子 EMA（立即输出）；ROC 仅在证明与小数 `pct_change` 等价后迁移。RSI/MACD/BBANDS/ATR/OBV 暂无现有调用方。
- [x] GPT Reviewer：审查数值和时间对齐风险，发现空输入与 ATR 缺失值问题，均已修复并补测试。
- [x] Coordinator：迁移既有调用方；214 项测试、Ruff 和 600 根 EMA/因子固定样本等价脚本通过。
- [x] 更新 `indicators/` 使用说明及索引，记录公式来源与差异。

## 参考

- TA-Lib 官方指标目录：https://ta-lib.github.io/ta-lib-python/funcs.html
- pandas EWM 定义：https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.ewm.html
- pandas rolling 定义：https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.rolling.html

## 迁移边界

- `indicators/trend.py` 的 EMA 使用 `adjust=False, min_periods=span`；`indicators/factors.py` 的 EMA 使用 `adjust=False` 默认预热。两者不可统一成同一个默认值。
- `zscore`、波动率与区间扩张属于项目特定因子，不以 Bollinger Bands 或 ATR 替换。
- 前瞻收益标签、手续费、仓位移位、UTC 日线门控和止损逻辑不纳入指标迁移。
