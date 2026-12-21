# OKX Quant V2 Refactor — Multi-factor Research & Demo Framework

本工程是在原 V2 多因子研究包基础上重构，保留并整理原有 Alpha 因子、因子挖掘和半凯利模块，补充策略、监测、回测、执行、风控、存储和报告目录。

> **安全状态：研究 / Demo 框架。不是可直接无人值守实盘的生产系统。默认没有私有下单 API，也没有启用实盘交易。**

## 1. 目录结构

```text
config/          YAML 配置模板
strategies/      Alpha 因子、因子挖掘、信号生成
monitoring/      行情、仓位、风控监测与 Telegram 通知
backtest/        OHLCV 数据、成本模型、回测、walk-forward、绩效
execution/       OKX 公共行情客户端、订单状态机、幂等意图、对账
risk/            半凯利、动态杠杆上限、仓位预算、风控、Kill Switch
storage/         SQLite 事件与订单意图持久化、恢复门控
reports/         绩效与交易成本分析
tests/           核心模块单元测试
```

## 2. 默认交易设定

- 交易所：OKX
- 合约：USDT 永续
- 标的：BTC、ETH、SOL、XRP、DOGE
- 周期：1H
- 环境：Demo
- 初始模拟权益模板：10,000 USDT（可在 `config/settings.yaml` 修改）
- 杠杆允许配置范围：1–50 倍；默认策略杠杆上限 2 倍
- 仓位：半凯利估计仅作为输入，最终仓位还受止损风险预算、单币上限、组合上限、最小下单量和风控约束

50 倍只是可配置的交易所上限，不是推荐值，也不是信号越强就自动满杠杆。杠杆不能增加策略 Alpha，只会放大保证金占用和亏损速度。

这五个标的是按 OKX 公开 instruments 列表中的 live 线性 USDT 永续状态及单日公开成交额筛出的研究流动性白名单（2026-11-16 快照）。它不代表账户获准交易，也不保证长期流动性或样本外策略有效性；部署前应重新核对公开合约状态与账户权限。

## 3. 安装

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

在 `okx_quant_v2_refactor/.env` 本地配置所需凭证；程序也会把仓库根目录 `.env` 作为后备配置读取。若两个文件都定义同一变量，框架目录的 `.env` 优先；系统环境变量始终优先于文件配置。`.env` 已在根目录和框架目录的 `.gitignore` 中忽略。不要把密钥提交到 Git，也不要在聊天中发送密钥。API Key 禁止提币权限。

如需通过本机代理访问模型 API，可在 `.env` 中取消注释示例的 `HTTPS_PROXY`（HTTPS 请求）和 `HTTP_PROXY`（HTTP 请求）；示例使用 `http://127.0.0.1:7890`，请按代理实际监听地址调整。`requests` 会自动读取这些标准代理环境变量；默认示例不启用代理。

## 4. 研究策略与运行方式

```bash
python -m strategies.factor_mining --inst BTC-USDT-SWAP --bar 1H --days 125 --horizon 6
```

该脚本输出探索性 Spearman IC。它仍然是研究报告，不是样本外 Alpha 证明。因子筛选前应完成多币种、多个预测周期、训练/验证/样本外测试、purge/embargo、显著性修正和交易成本评估。

`strategies/trend_following.py` 提供一个可运行的 EMA 趋势策略样例。它只用当前及过去的收盘价产生 `-1/0/+1` 信号；回测从下一根 bar 才应用信号。

## 5. 回测

### 获取并对齐 OKX 历史数据

在工程目录运行下列命令，可按 `config/settings.yaml` 中的品种和周期下载已收盘 K 线，检查 OHLC、重复时间戳和时间连续性，并生成严格交集的长表：

```bash
python -m backtest.fetch_market_data --days 730 --include-funding --funding-days 90
```

默认输出到 `data/YYYY-MM-DD/okx_1H/`（上海日期），包含逐品种 OHLCV CSV、`aligned_1H.csv`、独立的 `funding_*.csv` 和 `metadata_1H.json`。历史快照在 `data/2026-11-16/`，13 品种研究数据及报告在 `data/2026-11-17/`。K 线时间戳为 UTC Unix 毫秒开盘时间；不完整 K 线会被丢弃，任何内部缺口都会使下载失败，不会插值或前向填充。资金费文件保存 OKX 实际结算记录；可用历史范围可能短于 K 线范围，不能把覆盖范围外或缺失结算记录直接当成零费率。

当前工作区已生成五个配置永续合约的两年 1H 样本（每个 17,519 根连续 K 线、共同对齐 17,519 个时间点）和最近 90 天资金费记录（每个 270 条）。重新运行下载命令会按当前公开数据更新文件。

准备 `ts,open,high,low,close,volume` 格式的 CSV，放入对应日期的 `data/YYYY-MM-DD/`。回测引擎示例：

```python
import pandas as pd
from backtest.backtest_engine import run_signal_backtest
from backtest.performance import summarize

bars = pd.read_csv("data/2026-11-16/okx_1H/BTC-USDT-SWAP_1H.csv")
# signal 必须由只使用当时可得数据的策略生成，取值 -1/0/+1
result = run_signal_backtest(bars, signal_col="signal")
print(summarize(result["net_return"]))
# Funding defaults to 0; provide funding_rate_col/rate data to include it.
# Funding columns must contain 0 outside settlement intervals (blank/NaN is rejected).
# Any open terminal position has no final liquidation fee/slippage in these metrics.
```

从工程目录运行：

```bash
python -m backtest.run_backtest
python -m backtest.run_backtest data/2026-11-16/okx_1H/BTC-USDT-SWAP_1H.csv --strategy factor
python -m backtest.run_backtest data/2026-11-16/okx_1H/BTC-USDT-SWAP_1H.csv --strategy ema --fast 12 --slow 48
```

默认策略为多因子策略，周期、IC 窗口、最小观测数和 long/short 阈值读取 `config/settings.yaml`，也可用 CLI 参数覆盖。不传 CSV 时，程序使用固定随机种子的合成行情，仅用于检查策略时序、换手计费和绩效统计；该结果不代表真实市场表现。提供 CSV 时要求 `ts,open,high,low,close,volume` 列；多因子策略还要求时间戳唯一、连续且间隔与配置 bar 一致。

因子信号在 bar 收盘后生成，回测假设在下一根 bar 开盘成交，并以开盘到开盘收益计价；手续费和滑点在成交开盘行扣除。IC 标签按下一根开盘入场、持有配置 horizon 个开盘区间计算，且只有退出价格已出现的标签才进入权重窗口。资金费默认记为 0；可通过 `--funding-rate` 提供统一的每区间有符号资金费率，或通过 `--funding-rate-col` 指定 CSV 中的逐区间费率列。正费率表示多头支付、空头收取，负费率相反；费率列在非结算区间必须显式填 `0`，空值/NaN 会报错，且不会静默删除对应 OHLCV bar。最后一根开盘不执行新信号，尾仓不强制平仓，因此未计尾仓最终平仓手续费/滑点。回测仍假设全额成交；未模拟盘口队列、部分成交、撤单延迟、冲击成本、强平撮合或交易所保证金档位，不能作为实盘收益证据。

该入口一次只回测一个标的，尚未构建跨币种组合、协方差约束或组合风险预算。它仍是单资产研究基线，不是可实盘策略。

## 6. 风控原则

1. 先检查行情新鲜度、数据有效性、最小合约张数和精度。
2. 用账户权益、止损距离、手续费、滑点和资金费估算可承受名义仓位。
3. 半凯利需要足够的独立样本，且输入收益必须扣除全部交易成本。
4. 若预期净收益不大于 0，或最小下单量超过风险预算，必须跳过。
5. 亏损仓位禁止摊平加仓。
6. 组合总敞口、日亏损、连续亏损、回撤和强平缓冲必须由独立风控检查。
7. Kill Switch 当前只提供阻止新订单的逻辑；一键撤单/平仓仍需经过单独实现、Demo 验证和人工确认。

## 7. 订单执行安全边界

已提供订单状态机、Client Order ID 生成、订单意图去重和持仓差异比较的基础模块。**当前没有完整私有 API 下单适配器，也没有完成真实 OKX 订单查询、撤单、成交回报订阅和自动对账。** 网络超时必须先查询原 Client Order ID 的状态，不能盲目重发；重启后必须先从交易所读取真实挂单、成交、余额和持仓，再开放新订单。

## 8. Telegram

`monitoring/telegram_notifier.py` 从环境变量读取 `TELEGRAM_BOT_TOKEN` 和 `TELEGRAM_CHAT_ID`。模块已提供消息发送方法；需要在运行服务中将成交、风控、异常和恢复事件接入通知。当前尚未接入完整 OKX 成交事件流。

## 9. DeepSeek（可选研究接口）

`strategies/deepseek_client.py` 提供 DeepSeek Chat Completions API 客户端，使用官方 OpenAI 兼容接口。复制 `.env.example` 为框架目录下 `.env` 后，在本地配置 `DEEPSEEK_API_KEY`；可选配置 `DEEPSEEK_BASE_URL`、`DEEPSEEK_MODEL` 和 `DEEPSEEK_TIMEOUT_SECONDS`。默认模型为 `deepseek-flash`。客户端以 `complete(messages)` 返回文本，也提供 `chat_completion(messages)` 返回原始响应 JSON。调用客户端时会自动加载框架目录 `.env`，并将仓库根目录 `.env` 用作后备。

```python
from strategies.deepseek_client import DeepSeekClient

answer = DeepSeekClient().complete([
    {"role": "user", "content": "Summarize the supplied research notes."}
])
```

该接口仅供研究/辅助分析使用，当前没有接入自动下单、信号生成或风控决策；模型输出不得直接作为交易指令。不要将 API Key 提交到 Git 或发到聊天中。DeepSeek API 调用会按账户当前价格计费。

## 10. GLM（可选研究接口）

`strategies/glm_client.py` 提供智谱 GLM Chat Completions 客户端。在框架目录 `.env` 中设置 `GLM_API_KEY`；可选配置 `GLM_BASE_URL`、`GLM_MODEL` 和 `GLM_TIMEOUT_SECONDS`。默认 API 地址为 `https://open.bigmodel.cn/api/paas/v4`，默认模型为 `glm-5.3-flash`。客户端提供 `complete(messages)` 返回文本，以及 `chat_completion(messages)` 返回原始响应 JSON。客户端会自动加载本地 `.env` 文件。

```python
from strategies.glm_client import GLMClient

answer = GLMClient().complete([
    {"role": "user", "content": "Summarize the supplied research notes."}
])
```

该接口仅供研究/辅助分析使用，未接入自动下单、信号生成或风控决策；模型输出不得直接作为交易指令。不要将 API Key 提交到 Git 或发到聊天中。

## 11. 测试

在 `okx_quant_v2_refactor` 目录运行：

```bash
pytest -q
```

工作区根目录的 `pytest -q` 运行执行层硬化测试；两套代码使用相同的 Python 顶层包名（`execution`、`storage`），所以测试分别运行，避免模块导入串线。

测试覆盖核心状态机、对账、最小下单量拒绝、净收益风控和数据校验。它不代表交易所集成测试或 Demo 实盘链路验收。

## 12. 上线前必须完成的工作

- OKX Demo 私有 API 签名、账户模式、持仓模式和合约规格适配
- 订单全生命周期状态机与真实成交回报
- 超时未知状态查询、幂等持久化、断线重连和重启恢复
- 交易所原生止盈止损、撤单和紧急处置流程
- 资金费历史数据、盘口深度滑点、部分成交和冲击成本回测
- 多币种组合协方差、风险预算和保证金/强平距离校验
- Purged walk-forward、样本外检验、参数稳定性与多重检验修正
- TCA、策略衰减告警、日志、进程守护、压力测试和故障演练

**不要在这些项目完成并通过 OKX Demo 验收前启用真实资金自动交易。**
