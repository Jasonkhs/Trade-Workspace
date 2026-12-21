# 可复现研究口径

本目录是研究与离线 Paper 系统。`config/requested_universe.yaml` 列出用户指定的 13 个 OKX USDT 永续产品。`backtest/instrument_audit.py` 逐次查询 OKX 公开 `SPOT`/`SWAP` 产品列表，保存产品状态、合约面值、张数及价格步长。公开 `live` 不等于目标账户获准交易；订单路径仍须另行读取账户产品、模式、余额与可开张数。

## 数据

`python -m backtest.fetch_market_data --config config/requested_universe.yaml --out-dir data/2026-11-17/requested_1H --days 90 --include-funding --funding-days 90`

下载 OKX [历史已确认 K 线与资金费结算记录](https://www.okx.com/docs-v5/en/)。脚本拒绝重复、价格不自洽、缺口及未完成 K 线，并把文件 SHA-256 写入清单。OKX 官方文档说明资金费历史最多约三个月；因此不能把两年 K 线当成两年已扣真实资金费的合约回测。报告再核对清单哈希及逐产品资金费结算间隔。当前 `CL-USDT-SWAP` 为 4 小时，其余请求品种为 8 小时；产品日程变化时必须用 OKX 当时的结算规则重新验证，不可直接改参数绕过缺口。

`石油` 在当前配置中对应 WTI 原油 `CL-USDT-SWAP`；Brent `BZ-USDT-SWAP` 是另一个产品。[OKX API 更新日志](https://www.okx.com/docs-v5/log_en/)列出二者为大宗商品合约。[OKX 公共 instruments API](https://www.okx.com/api/v5/public/instruments?instType=SWAP) 是每次运行时的产品状态来源。美股、黄金及原油在本次公开清单中是永续产品；四个加密资产另有 USDT 现货。现货仅买入持有，卖空须使用适用的保证金或合约权限。

## 回测与统计

`backtest/research_report.py` 固定 EMA 12/48 信号，收盘后决策、下一根开盘交易，计双边手续费、滑点和实际资金费；资金费缺失区间不计入严格报告。多品种按完全相同的 UTC 1 小时交集相加。前 60% 的每品种**扣费后**策略收益用于估计缩减半凯利仓位；收益均值非正或样本不足时仓位为零。每品种还受假设 2% 止损距离的 0.25% 权益风险预算、15% 名义上限约束，组合总名义上限 60%；回测杠杆为 1 倍。这是仓位预算，**当前 bar 引擎没有模拟止损成交**，实际亏损可超预算。后 40% 留出期冻结仓位，一次评估。输出总收益、年化收益/波动/Sharpe/Sortino、最大回撤、Calmar、逐 bar 胜率、成本、换手、逐品种表现、双倍执行成本和移除单品种的敏感性。年化数字在短样本上极不稳定，应同时看原始区间收益和样本长度。

BTC Ahr999 的准确信号输入来自 `config/btc_ahr_hourly.yaml` 下载的 BTC-USDT **现货**小时 K 线。只用一天 24 根全部已完成的 K 线生成当日收盘，再在下一日开盘后让 Ahr999 生效。高于 1.2 时禁止 EMA 新开 BTC 多头，低于 0.45 时禁止新开空头；反 Ahr999 定义为 `1/Ahr999`，用于同一阈值的倒数表达。若 200 个完整 UTC 日的预热不足、文件哈希改变或研究区间任一小时缺指标，报告拒绝运行。Ahr999 是研究性估值过滤器，此次规则没有经过独立长期样本外检验。

复现完整组合报告：

以下命令使用已有快照的日期目录；进行新一轮下载时省略 `--out-dir`，程序会按上海当天日期创建对应数据集目录，避免写入旧日期快照。随后把报告命令的输入路径改为新日期。

```powershell
python -m backtest.instrument_audit
python -m backtest.fetch_market_data --config config/requested_universe.yaml --out-dir data/2026-11-17/requested_1H --days 90 --include-funding --funding-days 90
python -m backtest.fetch_market_data --config config/btc_ahr_hourly.yaml --out-dir data/2026-11-17/btc_ahr_1H --days 300
python -m backtest.research_report --data-dir data/2026-11-17/requested_1H --instruments QQQ-USDT-SWAP SPY-USDT-SWAP SNDK-USDT-SWAP AAPL-USDT-SWAP AMD-USDT-SWAP NVDA-USDT-SWAP INTC-USDT-SWAP XAU-USDT-SWAP CL-USDT-SWAP BTC-USDT-SWAP ETH-USDT-SWAP SOL-USDT-SWAP XRP-USDT-SWAP --funding-interval CL-USDT-SWAP=4 --btc-ahr-dir data/2026-11-17/btc_ahr_1H --output data/2026-11-17/requested_report.json
```

7 天移动区块自助法给出**历史留出期平均日净收益的条件区间**。它只描述在固定策略、固定样本和近似局部相关性下的抽样波动，不能解释成未来赚钱概率或整个系统可信度。区间若跨零，证据尤其不足。未记录所有试验次数，因而未计算 [Deflated Sharpe Ratio](https://www.davidhbailey.com/dhbpapers/deflated-sharpe.pdf) 或 [Probability of Backtest Overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf)。后续调参须先登记参数空间，在时间顺序 walk-forward 内选择，并保留从未参与选择的最终留出段。

## 已知模型边界

当前研究引擎假设开盘价全额成交；没有盘口队列、冲击成本、跳空止损、保证金档位、强平、部分成交和期末平仓费用。持仓及杠杆规则与离线 Paper 引擎尚未形成同一事件账本。因此报告为历史研究证据，不能用于自动实盘放行。OKX [API 文档](https://www.okx.com/docs-v5/en/)规定的账户产品与交易权限须在 Demo 环境逐个核验。

BTC 的 Ahr999 指标定义为 `(BTC 当日价格 / 200 日定投成本) × (BTC 当日价格 / 长期拟合价格)`；[早期研究报告](https://www.xtradingtime.com/books/hodl-bitcoin.pdf)给出了该形式。它是 BTC 的周期估值启发式，不能直接移植到 ETH、美股或原油。所谓“反 Ahr999”必须明确是高估区对称信号的**本项目定义**，而不是另有经验证的独立指标。
