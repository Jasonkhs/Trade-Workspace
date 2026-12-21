# 代理文档索引

- [workflow/done/261127-public-data-validation.md](workflow/done/261127-public-data-validation.md)：已完成的公开真实数据v3基线、协作及验收记录；盈利门槛未通过。
- [public-data-handoff.md](public-data-handoff.md)：DSH公开归档与30个固定cohort初版交接；最终修复以public-fix-handoff.md和归档计划为准。
- [zcode-public-review.md](zcode-public-review.md)：ZCode实际Hi、审查exit 0证据与完整静态结论；并行快照可能过时，最终状态见归档计划。
- [Notion项目](https://app.notion.com/p/42528bf4c52f81ce82b1f57e0ae34a51)：当前分工、进展、问题与验收记录。

- [architecture.md](architecture.md)：研究系统范围、数据与时间契约、公共接口、所有权和独立验收标准。
- [data-handoff.md](data-handoff.md)：数据层与因子层（阶段 1，DeepSeek）实现与使用说明。
- [research-handoff.md](research-handoff.md)：预处理/评估/合成（阶段 1，GLM）接口、配置键与诊断。
- [execution-handoff.md](execution-handoff.md)：风险/优化/回测（阶段 2）接口、平方根冲击公式、约束降级策略、对冲与情景 helper。
- [reports-handoff.md](reports-handoff.md)：报告/入口/配置（阶段 2，GLM）流水线与产物说明。
- [workflow/done/261126-quant-research.md](workflow/done/261126-quant-research.md)：已归档的实施计划、关键决策与验收交接。

## 全局约束

- [audit-findings.md](audit-findings.md)：独立测试发现、修复回归证据与研究框架验收边界。

- 项目独立于 FactorMining 和 okx 交易项目，禁止修改其文件或读取凭据。
- 合成研究及公开真实数据v3基线已完成；79 tests、lint/format通过，不下单。
- v1/v2已作废留存，缺资金费、权重单位、分段和跨断档问题已修复；v3 2025收益-14.38%，盈利验收未通过，属于已见OOS后的纠错复核。
- GLM两轮error及native额度中断已记录；Codex与独立DSH测试完成复核，计划已归档。
- PIT available_at、标签成熟时间、T+1执行和退市结算是跨模块硬约束。
- 研究数字来自代码实际运行；合成数据不能用于宣称盈利或策略有效。

