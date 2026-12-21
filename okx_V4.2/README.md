# OKX V4.2 模拟盘只读看板与离线验收

[离线研究与双引擎对照](backtest/README.md#离线研究与双引擎对照)可在 PowerShell 7 中运行 `.\Compare-Study.ps1`。默认用已见的 BTC 现货小时线开发、冻结，再用本机 Freqtrade 独立回放，不接入模拟盘或交易账户。

双击 `OKX-Demo.cmd` 打开[实时 K 线及持仓](http://127.0.0.1:8767/)，同时查看全仓动态杠杆试算和拦截原因。需要相邻 V4 的 SDK、原 Demo 凭据和本地账本。[启动及验证说明](.agentdocs/workflow/261213-demo-monitor.md)

行情和自动执行状态各自刷新。交易所请求失败时，仍可从本地账本查看最后一次成功轮询、小时线决策和冻结原因。止损覆盖和资金费差额随行情快照更新。[断线排查与费用核对](.agentdocs/workflow/done/261214-demo-health.md)

在本目录运行 `..\okx_V4\.venv\Scripts\python.exe -B -X utf8 run.py` 打开本机只读看板。加参数 `v42` 可生成新一轮离线证据。详见[运行及验收说明](.agentdocs/workflow/261213-v42-offline.md)。

默认 run.py 仅连接本地演练库。单独启动的 Demo 看板只读模拟账户。自动下单、实盘及自动解冻均未启用。以下 V4.01 历史说明仅供参考，旧版联机命令不适用于本目录。

## OKX V4.01 历史说明

本目录（`okx_V4`）从 `okx_v3` 建立独立副本，并将 `crypto-factor-lab` 收入 `factor_research/`。原 OKX 策略、回测和 Demo 命令保留；多因子模型作为离线研究子系统运行，不向订单执行模块传递信号。两套代码均有 `backtest/` 等同名模块，因此研究入口使用独立工作目录启动。当前研究结果未达到实盘准入标准；**本副本尚未经过实盘验收**。

在本目录用 PowerShell 运行 `.\.venv\Scripts\python.exe run.py` 或双击桌面「OKX 模拟交易看板」，即可在默认浏览器查看只读看板。持续运行 `run.py demo` 时自动打开对应 Demo 配置和账本的 BTC 看板。后台任务可加 `--no-dashboard`，单轮 `--once` 自动跳过。启动看板不会解除交易冻结。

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
| `factor_research/` | 截面多因子离线研究源码、配置、测试、公开数据缓存和历史报告 |
| `position_engine/` | BTC 现货与永续的离线仓位规划、独立风控和模拟账本 |

## 安装与运行

```powershell
cd D:\Work\Trade\okx_V4
py -3.12 -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python run.py backtest --strategy ema
.\.venv\Scripts\python run.py paper --strategy ema --json
.\.venv\Scripts\python run.py research
.\.venv\Scripts\python run.py position fixtures/scenario.json --check-expected
```

`research` 默认使用 `factor_research/configs/smoke.yaml`，产出写入该子目录下的 `reports/output_smoke/`。公开数据纠错复核可显式传入 `--config configs/real_binance_v3.yaml`；该配置可能访问 Binance 公开归档，不产生订单。详情及结果边界见 [多因子项目说明](factor_research/README.md)。

`run.py` 还支持 `download`、`observe`、`demo`。`download` 访问公开行情接口；`observe` 只读轮询。V4.01 的 `demo` 仍可观察和管理已有仓位，新增开仓已暂停，直到限价审批与交易所订单能严格绑定。以上命令从本目录运行，交易参数读取 `config/` 下的 YAML，根 `config.yaml` 仅记录原交易入口路径。

`position` 从 `position_engine/` 运行 BTC 仓位引擎的离线场景回放，支持 `--output` 导出审计 JSON；输入与输出相对路径都基于该子目录。BTC 纸面新开仓已接入 PME 规划和独立审批，旧半凯利结果仍作为仓位上限；非 BTC 暂停新开仓，已有仓位可平。纸面行情容量和保证金档位为显式模拟参数，不构成真实 OKX 风险限额。接入边界见 [V4.01 记录](.agentdocs/workflow/261211-v401-position-replacement.md)。

`position_engine/demo_adapter.py` 已提供 Demo 只读快照映射及失败关闭测试。当前尚缺已核验的逐仓保证金档位和 BTC 逐仓专属抵押品来源；因此无法形成真实可批准的 PME 快照，也不会恢复 Demo 新开仓。
已用现有 Demo 环境只读确认 BTC 合约、盘口、标记价、账户、费率、仓位和挂单接口可用；适配层按合约 `groupId` 匹配费率。逐仓档位接口仅返回仓位上限，仍缺维持保证金率和可信逐仓专属抵押品，详见 [V4.01 记录](.agentdocs/workflow/261211-v401-position-replacement.md)。

真实密钥放本地 `.env` 或 `.env.demo`，不纳入项目副本。实盘写入开关保持关闭。`run.py` 没有实盘入口。

## 多因子研究

新增的 [固定候选筛查器](backtest/README.md) 对现有十因子和两个研究专用候选进行训练/验证时间切分，输出单标的 RankIC 和扣手续费、滑点后的事件收益。研究来源、2026-11-19 的四标的结果及[订单准入标准](docs/factor_research_2026-11-19.md)已记录。订单规划器只生成离线意图，不连接交易 API；本轮候选均未获得自动下单准入。

行情下载后另有 `prepared_<bar>.csv` 多标的面板和 `prepared_<instId>_<bar>.csv` 单标的文件：它们在保留原始价格的同时附带点时归一化特征，并删除无法计算上一根基准的共同首行。格式与缺口处理见 [数据预处理说明](backtest/README.md)。

## 验证

```powershell
.\.venv\Scripts\python -B -m pytest -q tests
.\.venv\Scripts\python -B verify_equivalence.py
Push-Location position_engine; ..\.venv\Scripts\python -B -m pytest -q tests; Pop-Location
```

`verify_equivalence.py` 用 `tests/fixtures/` 中固定的 600 根 BTC 1H 基线，对比 EMA 与因子策略的信号和逐根回测结果，容差为 `1e-8`；结果写入 `backtest/results/equivalence.json`。多因子子系统的测试在其目录内运行：`..\.venv\Scripts\python -m pytest -q tests`。

本次 V4 验收：OKX 测试 237 项通过，EMA 与原因子策略均与固定基线等价；多因子 79 项测试逐文件分组通过（单进程全量运行因内存不足中止）；`run.py research` 使用合成数据完成 150 天 × 40 币冒烟，生成 74 个文件，报告无运行错误。公开真实数据 v3 未在本次重新回测，历史配置、冻结币池与报告已原样复制并校验哈希。

2026-12-11 仓位引擎接入验收：PME 136 项与 28 个 subtest、OKX 根目录 238 项、因子研究 82 项通过；两组 PME 合成场景预期检查通过，EMA 与 factor 基线继续等价。详见 [接入记录](.agentdocs/workflow/261211-btc-position-engine.md)。

## 版本变更

- **V4.01 · 2026-12-12**：BTC 纸面仓位改用 PME 审批并绑定模拟限价；非 BTC 暂停新开，Demo 暂停全部新开直到限价执行可验证；已有仓位退出流程保留。
- **V4.01 · 2026-12-12 补充**：新增严格的 Demo 只读快照适配与假客户端测试；缺真实数据源时继续阻断新开仓。
- **V4 · 2026-12-11**：接入隔离的 BTC 仓位管理引擎及 `run.py position` 离线回放入口；原策略、回测和 Demo 下单路径保持原样。
- **V4 · 2026-12-03**：从 `okx_v3` 建立副本，将 `crypto-factor-lab` 作为隔离的离线研究子系统接入；保留公开数据 v3 报告和原交易入口，不据研究结果启用自动下单。
- **v3 · 2026-11-19 数据预处理**：下载后新增多标的和单标的研究可用文件，保留原始 OHLCV 并附加点时归一化特征；明确预热剔除、重复、缺失和时间对齐规则。
- **v3 · 2026-11-19 多因子研究**：新增 12 个固定候选的单标的时间切分筛查与离线订单闸门；未改变既有策略或 Demo 订单路径。四标的研究结果和准入边界见 [研究记录](docs/factor_research_2026-11-19.md)。
- **v3 · 2026-11-19**：新增通用技术指标库；现有趋势、Ahr999、因子策略的移动均线与 EMA 改为复用该库，并用公式对照和回测等价验证锁定原行为。新增指标尚未用于交易信号。
- **v3 · 2026-11-18**：从 `okx_v1` 创建独立副本，修正代码静态检查发现的无用导入、局部模糊命名和表达式写法；保留公共接口及交易行为。Ruff、172 项测试和固定样本等价验证通过。详细改动见 [CHANGELOG-refactor.md](CHANGELOG-refactor.md)。
- **v1 · 2026-11-18**：将原研究层合并到项目根目录；保留根执行层实现，将原研究层缺少的 `execution/reconciliation.py` 与公开行情客户端并入；配置集中在 `config/`，测试集中在 `tests/`。移除中间目录后，离线测试和固定样本回测对比通过。

详细风险见 [ISSUES.md](ISSUES.md)，迁移记录见 [CHANGELOG-refactor.md](CHANGELOG-refactor.md)。原研究方法说明保存在 [docs/RESEARCH_METHOD.md](docs/RESEARCH_METHOD.md)。
