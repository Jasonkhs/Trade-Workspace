# 指标模块

`technical/` 提供可复用的技术指标函数，包含 SMA、EMA、ROC、RSI、MACD、布林带、真实波幅、ATR 和 OBV。函数签名、热身期、缺失值约定与公式参考见 [technical/README.md](technical/README.md)。指标计算只使用当前和历史行，不生成交易信号。

现有策略继续通过原入口调用指标：

| 原入口 | 技术指标复用 | 保留的策略语义 |
| --- | --- | --- |
| `trend.py` | EMA、SMA | EMA 满窗口后输出，UTC 日线门控由策略管理 |
| `ahr999.py` | SMA | 仅成本基准均线复用；币龄估值与分区不变 |
| `factors.py` | EMA、SMA | EMA 从首根有效价格输出；量能惊喜度保留原分母与 EPS |

`factors.py` 的动量与反转仍为小数形式的 `pct_change`；通用 `roc()` 输出百分数，两者不可直接替换。因子特有的 z-score、波动率、区间扩张、前瞻收益标签、手续费和仓位时序保持原公式。新增的 RSI、MACD、布林带、ATR 和 OBV 尚未加入任何交易策略；引入新信号须单独设计和回测。

迁移验证：`py -B -m pytest -q tests` 与 `py -B verify_equivalence.py`。等价脚本使用固定历史数据，只比较已有策略行为，不代表新增指标有交易收益。
