# .agentdocs 索引 —— 开发期关键约束速查

仅记录约束与索引，不创建空任务文档。详细规范见根目录 `AGENTS.md`（尤其第 9 节）。

## 已归档任务

- [双链和公开永续行情](workflow/done/261218-dual-chain-crypto.md)记录运行边界、数据契约、文件归属和验收条件。后续变更遵循[研究规范](../docs/research-standard.md)和[真实数据说明](../docs/data.md)。

## 长期关键记忆
- 默认双链 `dual`，同口径对照使用 `generation`，旧提案仅在 `classic` 执行。正式、试点和离线演练分开登记。公开试点固定为仅研究用途。
- 试验计数按实际尝试的窗口累计。生成器只获得训练期反馈与经过筛选的意见，严禁通过验证或测试细节改写。暂不接入交易。
- 项目目标：挖掘扣费后有效、样本外不衰减、低相关的因子，沉淀到 `state/library.json`；数字只来自 `src/backtest.py`。
- LLM 只做三件事：提假设、审计、挑错；不算数、不决定入库、不下单。
- 测试集（`splits.test`）迭代中不可见，仅 `--final` 使用一次（`state/test_used.lock`）。
- 硬闸门 `drop` 判定不可被 LLM 推翻；不得放宽 `src/sandbox.py` 限制或 `src/gates.py` 的 drop 条件。
- 改动 `config.yaml` 的阈值 = 改变研究协议，须记录研究协议理由（提交说明），并非绝对禁止。
- 运行时角色（GPT/DeepSeek/GLM + 代码引擎）与全部研究流程、阈值见 `AGENTS.md` 第 1–8、10 节。

## 开发期七角色（AGENTS.md §9.0）
- Coordinator：拆解分配任务，不写业务代码、不做深度代码探索。
- Architect：只设计不实现。
- Explorer：只读，不改任何文件。
- Implementer：只写业务实现，不擅改架构。
- Reviewer：只审不改。
- Tester：只写/运行测试，不改业务代码。
- Documenter：只改文档（AGENTS.md、README.md、.agentdocs/），不改业务。
同一轮内 Reviewer 不得与 Implementer 自查自审；产物落地为文件，不留空文档。

## 测试命令

下面的合成命令只在没有正式行情的独立副本执行。试点面板和研究库不得用于演练写入。
```
python -m pytest -q tests
python -m src.data_loader --synthetic
python -m src.orchestrator --mock --rounds 3
```

## 外部资料索引（四份参考文档）
以下路径相对本目录（`.agentdocs/`）：
- `../../Aeson-prompts-master/AI编程/代码规范/CodeGuidelines.md`
- `../../Aeson-prompts-master/AI编程/代码规范/CodeStyles.md`
- `../../Aeson-prompts-master/AI编程/全局提示词/Karpathy.md`
- `../../Aeson-prompts-master/AI编程/全局提示词/ReliableCoding/Codex.md`

约束总纲：仓库根 `AGENTS.md`。
