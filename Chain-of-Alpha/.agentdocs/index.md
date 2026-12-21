# 代理工作索引

## 已归档任务

- [独立实现与验证](workflow/done/261218-chain-of-alpha.md) 记录行情、因子、建模、测试接口与已验证的边界。
- [运行说明](../README.md) · [计算口径](../docs/method.md) · [实验记录与校验值](../docs/experiment.md)

## 共用约束

- 本目录是独立研究项目。只处理本地行情或明确选择的模型接口，不访问其他项目的凭据、账本和交易流程。
- 日期按交易日行序推进。未来收益仅用于标签，测试区间不能参与因子筛选、提示或拟合。
- 正式论文在 paper/2026.findings-emnlp.506.pdf。公式与示例提示冲突时，采用附录 D 的筛选条件及附录 E 的度量。
- 本轮研究固定的 12 条提案及基准配置在 examples/csi500_feedback.jsonl 和 examples/csi500_replay.json。已查看 2022 年至 2025 年上半年结果，不把该时段再用作独立的盲测。既有输出保持只读，后续研究使用新目录。
- 主回放在 runs/csi500-close，固定延迟对照在 runs/csi500-next-close。中证 1000 表 5 核对在 runs/table5-csi1000-full-membership。runs/superseded 仅供追溯已撤回输出。

