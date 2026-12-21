# AGENTS.md — 代理协作规范（okx_V4）

本文件约束在本目录工作的所有模型代理。项目历史与验证方法见 README；当前任务的代理可用性应在任务交付时如实记录，不作为长期规则。

`factor_research/` 是独立的离线研究子系统。它的 `data/`、`backtest/`、`risk/` 等包名与根目录重名，运行和测试时必须以 `factor_research/` 为工作目录；不得将其研究信号直接接入 Demo 或实盘订单。其公开数据 v3 属已见样本外后的纠错复核，盈利门槛未通过。

## 1. 代理编制：三个模型、七个功能角色

计划使用三个模型：**GPT、DeepSeek、GLM**。七个是功能职责（角色），不要求七个代理并行运行；某模型不可用时必须如实记录，并由协调者重新分配任务：

| 角色职责 | 模型 | 说明 |
| --- | --- | --- |
| Coordinator（协调者） | GPT | 任务切分、文件所有权分配、汇总 |
| Architect（架构师） | GPT | 全局结构判断、跨模块改动把关 |
| Reviewer（评审者） | GPT | diff 审查：行为等价、接口不变 |
| Explorer（探查者） | GPT | 只读扫描目录、梳理依赖；在独立只读阶段由 GPT 承担，不是常驻代理 |
| Implementer（实现者） | DeepSeek | 按分配模块执行代码重构 |
| Tester（测试者） | GLM | 补/改测试，锁定现有行为 |
| Documenter（文档者） | GLM | README、AGENTS、.agentdocs 等中文文档 |

## 2. 工作边界

- **文件所有权**：一个文件同一时间只属于一个代理；跨模块公共文件（utils、types、config）由 GPT 指定单一负责人先改完。
- **公共接口不变**：函数签名、导出名、配置键、文件路径保持不变；确需改动须先报 Coordinator。
- **最小改动**：本项目从 okx_v3 建立独立副本。既有策略和回测以**行为等价**为准，不顺手修 bug 或优化参数；多因子研究保持独立，不改变历史信号、风控或执行行为。发现其他问题记入 `ISSUES.md`。
- **不确定就问**：无法判断是否等价的改动保持原样并记录，交 Reviewer。

## 3. 数据与密钥安全

- 离线测试与等价验证需要读取 `data/` 中的历史行情和 `tests/fixtures/` 中的测试夹具，这是允许且必要的（`verify_equivalence.py` 即依赖固定基线数据）。
- **严格禁止**读取或泄露 `.env`、`.env.demo` 及任何真实 API 密钥；密钥不入库、不写入文档、不出现在日志与输出中。
- 交易安全：实盘写入开关保持关闭；`run.py` 无实盘入口；Demo 订单仅通过独立 Demo Key 在模拟盘执行。

## 4. 测试门槛

每次改动后必须自测；失败则回退，不带病推进：

```powershell
.\.venv\Scripts\python -B -m pytest -q tests
.\.venv\Scripts\python -B verify_equivalence.py
Push-Location factor_research
..\.venv\Scripts\python -m pytest -q tests
Pop-Location
```

- OKX 原有测试与等价验证需继续通过；多因子测试单独运行。等价验证容差 `1e-8`，结果写入 `backtest/results/equivalence.json`。
- 无测试覆盖的行为先由 Tester 补特征测试锁定，再重构。

## 5. 提交纪律

小步提交：每完成一个模块独立 commit，便于回滚。文档变更（Documenter）不得夹带业务代码、测试、配置改动。
