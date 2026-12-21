# 文档索引（okx_v3）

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

## 已完成任务

- [技术指标库与调用迁移](workflow/done/261119-technical-indicators.md)：指标函数、调用方等价迁移与验证记录。
- [多因子研究与订单闸门](workflow/done/261119-factor-research-order-plan.md)：固定候选、离线筛查、纯订单意图与验证。
- [下载数据预处理](workflow/done/261119-research-data-preprocessing.md)：归一化研究面板、单标的可用文件与数据质量验证。
- [代码与功能检查](workflow/done/261125-code-audit.md)：逐功能验证、离线复现异常、Demo 执行验收边界与修复优先级。

## 进行中

- [OKX 模拟盘 12 小时观察](workflow/261125-demo-12h-observation.md)：运行边界、实测修复、权益记录与结束后核对。

## 长期约束

- okx_v3 是 okx_v1 的独立副本；原策略和回测保持行为等价。用户授权新增通用指标计算函数，尚未将新增信号用于策略或下单。
- 禁止读取/泄露 `.env`、`.env.demo` 与真实密钥；密钥不入库。
- 允许且需要读取 `data/` 历史数据与 `tests/fixtures/` 测试夹具用于离线测试与等价验证。
- 每次改动必须通过 `py -B -m pytest -q tests` 与 `py -B verify_equivalence.py`。
- 代理编制为三个模型（GPT / DeepSeek / GLM）承担七个功能角色，见 AGENTS.md；具体某轮某个代理是否可用属于当轮情况，以当轮记录为准，不构成永久规则。
