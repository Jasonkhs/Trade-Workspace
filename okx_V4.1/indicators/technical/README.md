# indicators/technical

因果、可复用的 pandas/numpy 技术指标函数。所有函数仅使用当前及过去的输入，不向前看、不 bfill、不使用 center=True；滚动窗口在热身期内保持 NaN。输出为与输入共享同一索引的 pandas.Series，或列名明确的 pandas.DataFrame（MACD 与 Bollinger Bands）。

## 函数

| 函数 | 返回类型 | 说明 |
| --- | --- | --- |
| sma(values, window) | Series | 简单移动平均 |
| ema(values, span, min_periods=None) | Series | 指数移动平均，adjust=False；min_periods 默认等于 span，可传 0 从首根输出 |
| roc(values, period=1) | Series | 变化率（百分比），(close[t]/close[t-period]-1)*100 |
| rsi(values, period=14) | Series | 相对强弱指数，Wilder 平滑 |
| macd(values, fast=12, slow=26, signal=9) | DataFrame | 列：macd、signal、histogram |
| bollinger_bands(values, window=20, num_std=2.0) | DataFrame | 列：middle、upper、lower |
| true_range(high, low, close) | Series | 真实波幅 |
| atr(high, low, close, period=14) | Series | 平均真实波幅，Wilder 平滑 |
| obv(close, volume) | Series | 能量潮 |

## 因果性保证

- 所有滚动/指数窗口只读取当前及过去数据，不访问未来数据。
- 热身期内返回 NaN：sma 前 window-1 根、ema 默认前 span-1 根（min_periods=0 时从首根输出）、roc 前 period 根、rsi 前 period 根。
- 不使用 bfill、ffill、center=True。
- ROC 显式使用 `fill_method=None`，缺失价格不生成该段收益率。TR 缺失时 ATR 对应位置为 NaN；OBV 的收盘价或成交量缺失向后传播 NaN。EMA、RSI 使用 pandas EWM，缺失行可能保留此前平滑值；调用方还应检查原始行情完整性。
- 参数显式校验：窗口/周期必须为大于等于 1 的整数；macd 要求 slow > fast；num_std 必须大于 0。

## 与 TA-Lib 命名对应

| 本模块 | TA-Lib | 差异说明 |
| --- | --- | --- |
| sma | SMA | 一致 |
| ema | EMA | 使用 pandas ewm(adjust=False)；min_periods 默认 span，可 0 |
| roc | ROC | 返回百分比 |
| rsi | RSI | Wilder 平滑，热身期 period 根 NaN；平滑初始化可能与 TA-Lib 略有差异 |
| macd | MACD（macd/macdsignal/macdhist） | 本模块列名 macd/signal/histogram |
| bollinger_bands | BBANDS（middle/upper/lower） | 标准差使用总体标准差（ddof=0） |
| true_range / atr | TRANGE / ATR | Wilder 平滑 |
| obv | OBV | 首根 OBV 为 0 |

热身期与平滑初始化可能与 TA-Lib 不完全一致：本模块采用 pandas 的 ewm(adjust=False) 递归初始化，而非 TA-Lib 用首个周期的简单平均作为平滑种子。若需与 TA-Lib 逐值完全对齐，需单独核对。

## 参考来源

- https://ta-lib.github.io/ta-lib-python/funcs.html
- https://pandas.pydata.org/docs/reference/api/pandas.DataFrame.ewm.html

