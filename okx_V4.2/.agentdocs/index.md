# 文档索引（okx_V4.2）

- [Demo 执行状态、断线排查和资金费核对](workflow/done/261214-demo-health.md)
- [OKX Demo 实时看板与只读核验](workflow/261213-demo-monitor.md)
- [全仓动态杠杆试算与审批](workflow/261213-dynamic-leverage.md)
- [V4.2 离线验收与交接](workflow/261213-v42-offline.md)

- [离线策略研究和 Freqtrade 对照](workflow/done/261218-study-comparison.md) 涉及参数冻结、终审登记、同信号逐笔对照时读取。[运行说明](../backtest/README.md) · [研究任务书](../backtest/STUDY_PROMPT.md)

## 当前任务文档

- [BTC 永续自动模拟下单](workflow/261212-btc-demo-auto.md) 记录行情、审批与运行目录。

- [V4.01 仓位管理替换](workflow/261211-v401-position-replacement.md)：BTC 新仓位审批、非 BTC 开仓暂停、Demo 安全边界与验收。
- [BTC 仓位管理引擎接入](workflow/261211-btc-position-engine.md)：旧版与新版比较、隔离接入边界和验收。
- [小时级多因子纸面交易](workflow/261203-hourly-factor-paper.md)：实验边界、数据与记账方案、持续运行和验收状态。

## 索引

| 文档 | 内容 |
| --- | --- |
| [README.md](../README.md) | 项目定位、目录结构、安装运行、验证命令、版本变更 |
| [AGENTS.md](../AGENTS.md) | 代理协作规范：三模型七角色、文件所有权、最小改动、交易安全、测试门槛 |
| [agent.md](../agent.md) | 多模型重构方案的原始方法说明 |
| [PLAN.md](../PLAN.md) | 重构计划与任务切分 |
| [ISSUES.md](../ISSUES.md) | 已发现问题记录 |
| [CHANGELOG-refactor.md](../CHANGELOG-refactor.md) | 重构变更日志 |
| [VALIDATION_2026-11-17.md](../VALIDATION_2026-11-17.md) | 验证记录 |
| [verify_equivalence.py](../verify_equivalence.py) | 等价验证脚本（固定 600 根 BTC 1H 基线，容差 1e-8） |
| [indicators/README.md](../indicators/README.md) | 指标库入口、现有策略复用边界与验证方法 |
| [indicators/technical/README.md](../indicators/technical/README.md) | 常见技术指标、热身期、公式差异与参考来源 |
| [docs/factor_research_2026-11-19.md](../docs/factor_research_2026-11-19.md) | 因子文献与新闻假设、固定筛查结果、研究到订单的交接标准 |
| [backtest/README.md](../backtest/README.md) | 下载数据的原始与预处理产物、字段公式和缺口规则 |
| `docs/` | 原研究文档与方法说明（含 docs/RESEARCH_METHOD.md） |
| [factor_research/.agentdocs/index.md](../factor_research/.agentdocs/index.md) | 多因子离线研究的模块契约、历史基线与报告索引 |

## 已完成任务

- [多因子研究纳入 V4](workflow/done/261203-integrate-factor-research.md)：迁移范围、隔离方案与验收结果。
- [技术指标库与调用迁移](workflow/done/261119-technical-indicators.md)：指标函数、调用方等价迁移与验证记录。
- [多因子研究与订单闸门](workflow/done/261119-factor-research-order-plan.md)：固定候选、离线筛查、纯订单意图与验证。
- [下载数据预处理](workflow/done/261119-research-data-preprocessing.md)：归一化研究面板、单标的可用文件与数据质量验证。
- [代码与功能检查](workflow/done/261125-code-audit.md)：逐功能验证、离线复现异常、Demo 执行验收边界与修复优先级。

## 进行中

- [OKX 模拟盘 12 小时观察](workflow/261125-demo-12h-observation.md)：运行边界、实测修复、权益记录与结束后核对。

## 长期约束

- okx_V4 从 okx_v3 建立独立副本；原策略和回测保持行为等价。多因子研究在 `factor_research/` 内离线运行，不接入策略或下单。
- 禁止读取/泄露 `.env`、`.env.demo` 与真实密钥；密钥不入库。
- 允许且需要读取 `data/` 历史数据与 `tests/fixtures/` 测试夹具用于离线测试与等价验证。
- 每次改动必须通过 `py -B -m pytest -q tests` 与 `py -B verify_equivalence.py`。
- 代理编制为三个模型（GPT / DeepSeek / GLM）承担七个功能角色，见 AGENTS.md；具体某轮某个代理是否可用属于当轮情况，以当轮记录为准，不构成永久规则。
