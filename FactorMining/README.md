# FactorMining · 加密货币因子研究

从一个市场假设出发，让程序用历史数据检验公式，再把有改进空间的候选交回研究员。默认使用两条链，一条寻找新想法，一条保留原假设并针对问题改写。原来的三模型审查、硬性筛选和一次性终审继续生效。项目只做研究，不连接交易账户。

[研究规范](docs/research-standard.md) · [真实数据和停牌处理](docs/data.md) · [验收与对照](docs/validation.md) · [开发约定](AGENTS.md) · [论文原文](https://aclanthology.org/2026.findings-emnlp.506/)

## 先看实际结果

| 打开报告 | 数据和提案 | 观察到的结果 |
|---|---|---|
| [真实行情 · 双链](runs/crypto-dual/reports/factor_library.md) | 30 个永续合约，固定离线提案 | 10 个候选，30 次窗口试验，0 个通过。没有可改写的父本。 |
| [真实行情 · 仅生成](runs/crypto-generation/reports/factor_library.md) | 相同的行情、提案池、费用和试验规则 | 同样 10 个候选，30 次窗口试验，0 个通过。 |
| [合成演练 · 双链](evidence/synthetic-dual/reports/factor_library.md) | 含人为信号的模拟行情 | 3 轮共 15 个候选，实际发生一次改写。可追踪均值怎样被改成中位数。 |
| [合成演练 · 仅生成](evidence/synthetic-generation/reports/factor_library.md) | 同一合成样例，关闭改写 | 3 轮共 15 个新假设，可与上一行核对。 |

**这轮没有验证盈利能力或双链优势。** 真实行情来自公开历史档案，模型使用离线替身。两组真实行情演练都在本地引擎处淘汰所有候选，没有进入付费审计，没有生成可用的交易组合。合成演练只能说明程序如何流转。终审数据未用于这些实验。

## 三分钟试跑

本机已在本目录建立独立的 Python 环境。便携包包含处理后的试点行情和四组报告，不包含虚拟环境和原始月档。在其他电脑上先解压，按下方的[环境安装](#环境安装)创建环境，并把第一行改成实际项目路径。以下 PowerShell 命令会在新目录运行一次真实行情演练，不联网、不付费。更换运行目录名可以另存一组离线结果。

```powershell
Set-Location 'D:\Work\Trade\FactorMining'
$py = '.\.venv\Scripts\python.exe'
$out = "runs/try-dual-$(Get-Date -Format yyyyMMdd-HHmmss)"
& $py -X utf8 -m src.orchestrator --config configs/crypto_pilot.yaml --mock --strategy dual --rounds 3 --run-dir $out
```

这里的 3 是最多运行的轮数。按当前样例，连续 2 轮没有新增因子就会提前停止。输出目录由程序打印。以下两行分别在终端显示报告和试验计数，不改动数据。

```powershell
Get-Content -LiteralPath (Join-Path $out 'reports/factor_library.md') -Encoding utf8
Get-Content -LiteralPath (Join-Path $out 'state/counters.json') -Encoding utf8
```

如果想看两条链在同样预算下有什么区别，单独运行仅生成模式。使用不同目录保留两组状态。

```powershell
$control = "runs/try-generation-$(Get-Date -Format yyyyMMdd-HHmmss)"
& $py -X utf8 -m src.orchestrator --config configs/crypto_pilot.yaml --mock --strategy generation --rounds 3 --run-dir $control
```

若项目来自不含行情的源码副本，必须先按[公开归档转换说明](docs/data.md)准备试点面板。不能用模拟数据代替缺失的真实行情。

## 读懂一次改写

第一轮没有父本时全部提出新公式。后续每轮最多保留 2 个改进名额，其余为新假设。只有符合条件、确实需要改进的父本可以继续。每个根假设最多改写 2 次。失败经验可以提醒研究员避开重复方向，但已被硬性淘汰的因子不能借改名、换窗口或反号重新入库。

[合成样例中的完整历史](evidence/synthetic-dual/state/chains.json)里可搜索下列两个编号。`W` 代表预先提交的一组观察窗口，程序逐个试算，每个窗口计一次试验。

| 记录 | 提案 | 在演练中发生了什么 |
|---|---|---|
| `r0001-002` | `Mean($funding_rate,W)` | 对最近 W 天资金费率取平均。模拟审计要求检查极端值的影响。 |
| `r0002-005` | `Med($funding_rate,W)` | 保留原方向和 3、7、14 天三个候选窗口，改取中位数。重新计算、重新审查，保留父本和修改理由。 |

这次改写是为了演示分支，不能据此推断中位数在真实市场更有效。每一版都重新走完整流程。没有审计通过就不会自动进入组合。

## 三模型和本地引擎的职责

1. **GPT 提出公式**。在允许的字段和 40 个算子中选择，说明经济原因、方向和可能失效的市场。双链模式只解释白名单公式。查看[生成提示词](prompts/01_generate.md)和[改进提示词](prompts/01_optimize.md)。
2. **本地代码独立打分**。按训练期选窗口，验证期只复核。代码执行前缀一致性、方向、有效覆盖、排名相关性、扣费后收益、重复风险及多重检验。模型不能推翻代码的淘汰决定。见[评分规则](src/gates.py)。
3. **DeepSeek 审计**。复核计算与假设是否一致、有没有使用未来信息。只接受明确的审计通过及相应结论。
4. **GLM 风险复核**。对通过前面各关的候选独立审查。附条件记录保留在研究库中，不参加等权组合。缺审、拒绝或条件未满足时不得当作正式可用因子。

`dual` 为默认双链。`generation` 用相同公式解释器但只提新假设。`classic` 保留旧的受限 Python 提案路径，用于兼容性对照。经典模式的静态检查与受限执行不等于操作系统隔离，Windows 上还有超时限制，处理非可信代码时应在独立、限时且无凭据的环境中运行。普通研究优先选择双链。

## 数据与研究边界

- [首批公开配置](configs/crypto_pilot.yaml)覆盖[基础配置](config.yaml)的数据和日期。选定 30 个合约，以 UTC 日线计算。2022 年 9 至 12 月只用于历史窗口，2023 年训练，2024 年上半年验证。试点没有 2024-07-01 起的行情，禁止终审。
- [数据清单](data/crypto-pilot/manifest.json)记录日期、合约、单位、月档和输出校验值。[质量报告](data/crypto-pilot/quality.json)记录每个已知缺口。实际已知的交易所公告由配置单独声明，防止在日内已经停止交易后仍用收盘价成交。
- 基础配置的数据入口为 `data/panel/{field}.parquet`，每个字段一个时间 × 合约的宽表。时间索引按 UTC 日历保存，合约代码为列，缺失值不要从未来补齐。至少需要 `close` 和 `quote_volume` 或 `volume`。永续合约研究需要可靠的资金费结算记录。导入其他来源前按[数据说明](docs/data.md)另行核对合约单位、时间、退市与资金费用。
- 若要自己重复合成演练，请在**独立项目副本**中执行以下两条命令。第一条写入 `data/panel`，第二条以离线模型运行，默认写入 `runs/mock-dual`。已有正式数据时不要混写或删除。需要从头比较时，可为每次演练指定不同的 `--run-dir`。

```powershell
& $py -X utf8 -m src.data_loader --synthetic
& $py -X utf8 -m src.orchestrator --mock --rounds 3
```

## 运行记录和恢复

以下位置均相对于当前运行目录。一个目录只对应一种研究模式和输入。对同一组数据用原命令和原路径续跑时，已尝试的窗口继续占用预算。模式、协议或数据摘要不一致时程序拒绝混用状态。无法确认来源的旧状态应保留原件，不能直接手工改计数。

| 相对路径 | 什么时候查看 |
|---|---|
| `reports/factor_library.md` | 首先看入库结论、淘汰原因、估值状态、停止原因和逐版本说明。 |
| `state/run.json` | 核对是否为模拟模式、策略、时间、费用和输入摘要。 |
| `state/chains.json` | 追踪根假设、父本、版本、实际窗口、评分、审查与决策。 |
| `state/library.json`、`state/dropped.json` | 分别查接纳记录和淘汰记录。模拟库不能作为正式库。 |
| `state/counters.json`、`state/iterations.jsonl` | 核对试验消耗、连续未新增轮数和每轮日志。 |
| `logs/llm_calls.jsonl` | 复查本地模型消息。可能包含研究思路，请按研究数据管理，不要公开上传。 |

## 主动选择外部模型时

`--mock` 使用固定离线响应。实际请求外部服务必须显式改用 `--allow-api`，可能产生费用。按自己已开通的服务核对三个部署和接口地址。模型名称只是配置示例。默认凭据从 `OPENAI_API_KEY`、`DEEPSEEK_API_KEY`、`ZHIPUAI_API_KEY` 三个环境变量取得。不得把值粘贴到配置文件、命令历史或研究日志。服务缺失时程序应停止。不要给他人提供的任意模型地址发送密钥。

研究员会获得允许的字段、研究规则、已有公式与裁剪后的反馈。审计和风控角色还会收到提案、聚合指标和审查材料。请先确认允许把这些研究内容提供给选定服务。这里仅给出主动启用后的命令示例，本次交付没有发出付费模型请求。

```powershell
& $py -X utf8 -m src.orchestrator --config configs/crypto_pilot.yaml --allow-api --strategy dual --rounds 1 --run-dir runs/research-dual
```

首次正式研究会登记目录及协议。研究专用试点与正式可终审研究分开登记，不能用更改目录的方式重置正式试验次数。`--final` 是一次性终审入口，仅限已冻结且具备完整测试段的正式研究。已锁定的研究不得继续迭代。不要在试点或模拟数据上运行，也不要删除 `state/test_used.lock`。

## 环境安装

本机可以直接使用已建好的 `.venv`。在其他 Windows 电脑上，建议用 64 位 Python 3.14，解压后进入包含本文件的目录，再运行以下命令。在项目内安装已验证版本，不改系统 Python。安装依赖需要访问软件包源，之后试点可离线执行。

```powershell
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements-win-py314.lock
& $py -m pip check
```

代码检查和自动测试在临时夹具内运行，不应使用正式密钥或现有研究状态。

```powershell
.\.venv\Scripts\ruff.exe check src tests
& $py -X utf8 -W error -m pytest -q tests
```

源码入口为[编排器](src/orchestrator.py)，核心模块见[双链](src/chains.py)、[公式解释](src/expressions.py)、[数据导入](src/import_crypto.py)、[时点检查](src/contract_events.py)、[回测](src/backtest.py)和[运行记录](src/research_run.py)。本项目保留原有等权合成。本阶段没有移植股票组合模型，也没有开展实盘交易。
