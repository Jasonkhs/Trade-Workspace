# OKX v3

本目录（`okx_v3`）是 `okx_v1` 的**独立副本**。既有策略与回测保持行为等价；本轮新增通用指标计算函数，尚未加入交易信号。本目录是单层的交易研究与 Demo 执行项目。策略、指标、监控、回测、风控和执行模块都直接位于项目根目录；不再需要 `okx_quant_v2_refactor/` 中间目录。当前策略研究结果未达到实盘准入标准，Demo 私有接口和真实模拟单仍需验收；**本副本尚未经过实盘验收**。

代理角色划分见 [AGENTS.md](AGENTS.md)，文档索引与长期约束见 [.agentdocs/index.md](.agentdocs/index.md)。

## 目录

| 目录 | 用途 |
| --- | --- |
| `strategies/` | EMA、因子及 Ahr999 策略信号 |
| `indicators/` | 现有策略指标入口与通用技术指标库，见 [指标说明](indicators/README.md) |
| `monitoring/` | 行情、仓位、风控监控及通知 |
| `backtest/` | 数据下载、回测、绩效计算与结果 |
| `data/` | 历史行情与研究输出 |
| `risk/` | 仓位与风险限制 |
| `execution/` | OKX 只读观察、Demo 订单与预检 |
| `storage/` | SQLite 交易状态与账本 |
| `bot/` | 无网络的纸面交易入口 |
| `config/` | 研究和执行配置；`config/paper/` 保留原纸面交易配置 |
| `tests/` | 所有模块测试及固定回测基线 |
| `docs/` | 原研究文档与方法说明 |

## 安装与运行

```powershell
cd D:\Work\Trade\okx_v3
py -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
py run.py backtest --strategy ema
py run.py paper --strategy ema --json
```

`run.py` 还支持 `download`、`observe`、`demo`。`download` 访问公开行情接口；`observe` 只读轮询；`demo` 可能提交模拟盘订单，需要独立 Demo API Key。以上命令从本目录运行，交易参数读取 `config/` 下的 YAML，根 `config.yaml` 仅记录入口路径。

真实密钥放本地 `.env` 或 `.env.demo`，不纳入项目副本。实盘写入开关保持关闭。`run.py` 没有实盘入口。

## 多因子研究

新增的 [固定候选筛查器](backtest/README.md) 对现有十因子和两个研究专用候选进行训练/验证时间切分，输出单标的 RankIC 和扣手续费、滑点后的事件收益。研究来源、2026-11-19 的四标的结果及[订单准入标准](docs/factor_research_2026-11-19.md)已记录。订单规划器只生成离线意图，不连接交易 API；本轮候选均未获得自动下单准入。

行情下载后另有 `prepared_<bar>.csv` 多标的面板和 `prepared_<instId>_<bar>.csv` 单标的文件：它们在保留原始价格的同时附带点时归一化特征，并删除无法计算上一根基准的共同首行。格式与缺口处理见 [数据预处理说明](backtest/README.md)。

## 验证

```powershell
py -B -m pytest -q tests
py -B verify_equivalence.py
```

本轮 226 项测试通过。`verify_equivalence.py` 用 `tests/fixtures/` 中固定的 600 根 BTC 1H 基线，对比 EMA 与因子策略的信号和逐根回测结果，容差为 `1e-8`；结果写入 `backtest/results/equivalence.json`。如保有原项目副本，可用 `--original <目录>` 做动态对比。

## 版本变更

- **v3 · 2026-11-19 数据预处理**：下载后新增多标的和单标的研究可用文件，保留原始 OHLCV 并附加点时归一化特征；明确预热剔除、重复、缺失和时间对齐规则。
- **v3 · 2026-11-19 多因子研究**：新增 12 个固定候选的单标的时间切分筛查与离线订单闸门；未改变既有策略或 Demo 订单路径。四标的研究结果和准入边界见 [研究记录](docs/factor_research_2026-11-19.md)。
- **v3 · 2026-11-19**：新增通用技术指标库；现有趋势、Ahr999、因子策略的移动均线与 EMA 改为复用该库，并用公式对照和回测等价验证锁定原行为。新增指标尚未用于交易信号。
- **v3 · 2026-11-18**：从 `okx_v1` 创建独立副本，修正代码静态检查发现的无用导入、局部模糊命名和表达式写法；保留公共接口及交易行为。Ruff、172 项测试和固定样本等价验证通过。详细改动见 [CHANGELOG-refactor.md](CHANGELOG-refactor.md)。
- **v1 · 2026-11-18**：将原研究层合并到项目根目录；保留根执行层实现，将原研究层缺少的 `execution/reconciliation.py` 与公开行情客户端并入；配置集中在 `config/`，测试集中在 `tests/`。移除中间目录后，离线测试和固定样本回测对比通过。

详细风险见 [ISSUES.md](ISSUES.md)，迁移记录见 [CHANGELOG-refactor.md](CHANGELOG-refactor.md)。原研究方法说明保存在 [docs/RESEARCH_METHOD.md](docs/RESEARCH_METHOD.md)。
