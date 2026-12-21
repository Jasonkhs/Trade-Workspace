# 多因子研究系统交付计划

## 已确定的范围

依据用户提供的完整流程文件，实现模块0–7，使用合成数据离线运行；真实数据API接入是可选后续。不调用交易账户，不触碰现有项目。

## 阶段与验收

1. 架构契约：已建立，见 ../../architecture.md。
2. 数据与研究层：DeepSeek实现data/factors；GLM实现preprocess/evaluation/combine；独立测试者验证PIT与统计时序。
3. 组合与回测层：DeepSeek实现risk/optimize/backtest；GLM实现reports/main及文档；测试者独立核对记账和风险约束。
4. 整体验收：全部测试、lint、完整默认配置运行、四模型比较、压力/容量/敏感性报告；将缺陷交原作者修复后回归。
5. 完成后更新验收记录并归档本文件，保留明确局限和未验证的实盘条件。

## 关键决策

- 独立Python3.12虚拟环境；不复用现有FactorMining的T+1收盘执行语义。
- 标签成熟包含执行延迟；严格按available_at选择修订版本。
- 交易参与率约束使用成交额/NAV，强平/退市必须进入实际持仓账本。
- 现金安全降级优先于放宽硬风险约束。
- LightGBM原生pred_contrib提供TreeSHAP解释，不新增shap依赖。
- CVXPY DCP及求解状态依据官方文档核对：https://www.cvxpy.org/tutorial/dcp/index.html 和 https://www.cvxpy.org/tutorial/intro/index.html 。Context7查询暂不可达，采用官方文档。

## 当前状态

已完成：53项测试、全库lint/format及420天110币默认全链路运行通过。具体证据和验证边界见 ../../audit-findings.md。真实数据API与实盘验收为可选后续。
