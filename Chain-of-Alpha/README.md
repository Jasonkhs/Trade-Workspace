# Chain-of-Alpha 独立研究实现

用股票日线提出因子公式、复算预测能力、按实际反馈改写公式，再训练组合模型并做历史回测。代码与其他交易工程分开，既不读取交易账户，也不下单。

[论文正式版](https://aclanthology.org/2026.findings-emnlp.506/) · [本地 PDF](paper/2026.findings-emnlp.506.pdf) · [方法与手算例子](docs/method.md) · [中证 500 实测与复算](docs/experiment.md)

## 先看结果

2022-01-04 至 2025-06-30，中证 500 指数累计 −19.57%。采用 8 个入选因子的组合扣费后，当日收盘成交累计 −27.45%，延迟到次日收盘成交累计 −19.17%。延迟组首日空仓，若以首次实际建仓的收盘价为共同起点，组合落后指数 1.07 个百分点。测试期平均 RankIC 为 −0.02954。这组小规模实验没有复现出论文报告的收益。

- [中证 500 当日收盘回测](runs/csi500-close/report.html) 和 [延迟一个交易日的对照](runs/csi500-next-close/report.html) 使用相同的 12 条固定提案。打开任一 HTML 即可看到曲线和入选公式。
- [在中证 1000 上核对论文表 5](runs/table5-csi1000-full-membership/report.html) 使用原文三条公式和成分完整的重叠时段。三条中有一条通过筛选。
- [只看到 2021 年底的筛选记录](runs/selection-2021/report.html) 和 [全部提案及退回原因](runs/selection-2021/history.jsonl) 可以追踪每次修改。
- [离线演示](runs/demo/report.html) 使用有意植入可预测信号的模拟行情，只验证计算流程。演示中的高收益不能解释为真实效果。

论文报告的是每次最多 1,000 条候选、3 次独立运行的实验，使用特定的语言模型和股票数据。这里的实测是小规模、可重复的公式回放。论文的模型接口已实现，交付时没有使用外部付费模型。

## 本机运行

在 Windows 打开 PowerShell。第一行切换到独立项目，第二行在本窗口记住项目内的 Python 路径。

```powershell
Set-Location 'D:\Work\Trade\Chain-of-Alpha'
$py = '.\.venv\Scripts\python.exe'
```

下面两行生成一个新的合成行情示例。不会联网，也不会覆盖已有实验。每次运行用一个未占用的目录名。

```powershell
$out = "runs/demo-$(Get-Date -Format yyyyMMdd-HHmmss)"
& $py -X utf8 -m chainofalpha demo --output $out
```

本机默认应显示 24 条提案、5 条入选。用资源管理器打开刚生成的目录，双击 `report.html`。同目录的 `market.csv` 可作列格式模板，也可以直接查看[现成的样例 CSV](runs/demo/market.csv)。

## 换成自己的日线

**第一步，准备 CSV。** 用 UTF-8 编码、英文逗号、小数点，每个交易日每只股票一行。下面只演示格式，三行不足以拟合模型。

```csv
date,symbol,open,high,low,close,volume,amount,in_universe,benchmark_close
2020-01-02,000001,10.00,10.60,9.90,10.50,50000,510000,1,3000
2020-01-02,000002,8.00,8.30,7.90,8.10,80000,648000,1,3000
2020-01-02,600001,12.00,12.10,11.90,12.00,10000,120000,0,3000
```

| 列名 | 必填 | 含义和要求 |
|---|---|---|
| `date`、`symbol` | 是 | 当地交易日 YYYY-MM-DD、股票代码。代码按文本保存，保留前导零。两列合起来必须唯一。|
| `open,high,low,close` | 是 | 开盘、最高、最低、收盘，均为正数。使用一致的复权和币种口径。|
| `volume` | 是 | 成交股数。若源数据以手记录，先按对应市场和产品的换算单位处理。零成交日不可交易。|
| `amount`、`vwap` | 否 | 成交总额、成交量加权均价。满足总额 ≈ 股数 × 均价。二者可在有依据时互推，都不提供则禁用相关公式。|
| `change` | 否 | 当日收盘减上一市场交易日收盘的**绝对涨跌额**，不是百分比。空值按相邻两日收盘计算，不跨缺测。|
| `in_universe` | 否 | 1 表示当天在股票池，0 表示不在。未提供则默认有行情的股票都属于当日池。入池前的行情可用于历史窗口，退池后也应保留价格供已有仓位估值。|
| `benchmark_close` | 否 | 当日指数收盘价，同一日只能有一个值。也可单独传入 `--benchmark data/index.csv`，表头为 `date,close`。二选一。没有基准就不计算超额指标。|

这是同日多只股票之间的比较。每个有效截面至少需要三只可比较的股票。保持完整的市场日历，缺一只股票的某一天可以不写那一行，但整天都无行时，仅凭 CSV 无法发现被遗漏的交易日。不要用未来价格补缺，也不要只挑今天还在指数中的股票。可选列没有任何数据时直接删除该列。用文本工具保留股票代码，避免表格软件自动去掉前导零。

**第二步，设置日期。** 把 [小规模离线配置](examples/offline.json) 复制成自己的配置，然后按行情覆盖范围编辑四个日期。编辑前可用下面命令复制到尚不存在的文件。

```powershell
Copy-Item -LiteralPath examples/offline.json -Destination my-run.json
```

- `train_start` 至 `train_end` 含两端，用于训练模型。
- `train_end` 后至 `valid_end` 用于验证和停止训练。生成与优化链可以使用以上两个区间的已成熟标签。
- `valid_end` 后至 `test_end` 仅用于冻结后的评估。三个区间都应留足窗口和未来收益跨度，建议先用数百个交易日。研究尚未定稿时加 `--mine-only`。
- `horizon` 默认为 10 个交易日。交易时点如希望更保守，设置 `execution_lag` 为 1。买卖费率以小数填写。示例配置中的较小预算和训练轮数是为快速试跑而设。

**第三步，只筛选，再回测。** 假设行情保存在 `data/my-market.csv`，先执行第一条检查筛选。如果需要训练并查看测试结果，再用第二条写入另一个新目录。

```powershell
& $py -X utf8 -m chainofalpha run --data data/my-market.csv --config my-run.json --offline --mine-only --output runs/my-selection
& $py -X utf8 -m chainofalpha run --data data/my-market.csv --config my-run.json --offline --output runs/my-test
```

如果要原样复用第一次的具体提案，可将第二条命令中的 `--offline` 改为 `--replay runs/my-selection/history.jsonl --runs 1`。程序从输入行情重新计算分数。出现 `no_factors` 表示没有公式达标，此时只输出筛选诊断，不强行拟合模型。

## 使用语言模型或固定公式

| 方式 | 提案来自哪里 | 适合的用途 |
|---|---|---|
| `--offline` | 本地规则模板按反馈选择调整方法 | 快速验证数据与双链流转，无需密钥 |
| `--replay 文件.jsonl` | 每行一条 JSON 提案，或既有运行的历史 | 复核指定公式、固定比较输入 |
| 配置 `provider=openai` 且加 `--allow-api` | 明确配置的 Chat Completions 兼容模型 | 真正由模型连续提出和优化公式，可能产生费用 |

[中证 500/1000 配置](examples/csi.json) 和 [标普 500 配置](examples/sp500.json) 按论文区间设置，日期和模型名须与自己的数据及部署相符。两种指数应分别提供行情文件。默认参数允许每轮 1,000 条提案、共 3 轮。**先限制为一次、少量提案**，确认接口和成本后再增加。以下示例只在主动选择远程模型时使用。

1. 把配置中的 `model` 改为自己有权限使用的模型或 Azure 部署名称。模型要能返回 JSON 对象并接受 `temperature` 与 `response_format`。论文所写的快照名不保证当前服务仍可调用。
2. 在当前 PowerShell 会话的 `COA_API_URL` 中指定**完整**的可信接口地址。普通兼容接口用 Bearer 鉴权，未设地址时默认为 `https://api.openai.com/v1/chat/completions`。[Azure 的接口](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/azureopenai/chat) 例如 `https://<资源名>.openai.azure.com/openai/v1/chat/completions`，使用 `api-key`。远程调用只允许 HTTPS。可信本机回环服务可使用 HTTP。
3. 密钥仅取自进程环境变量 `COA_API_KEY`。不要写进源码、配置、URL、对话或命令历史。远程提案会发送字段名、算子、研究要求和之前的公式、描述、聚合分数，需确保可以把这些信息提供给选定服务。原始行情和测试期指标不放进提示词。

已经在当前会话安全配置好接口和密钥后，下面命令最多尝试 6 条提案，只做挖掘。完整历史若要续跑，可指定 `--resume-from runs/model-pilot` 并改用新输出目录。单次续跑要求数据、配置与服务地址匹配，预算仅可增加或保持。

```powershell
& $py -X utf8 -m chainofalpha run --data data/csi500.csv --config examples/csi.json --runs 1 --budget 6 --mine-only --allow-api --output runs/model-pilot
```

选择 `--strategy dual` 使用双链，`generation` 只产生新种子，`optimization` 从单个种子连续修改。每次无效、重复或未达标的提案都占用预算。比较不同策略时应固定相同的市场、期间、预算和费用。大规模实验的耗时会因历史跨度、通过数量及因子相似度计算而增加。

### 复核论文表 5

[三条原文公式](examples/table5.jsonl) 已按表 5 的数学表达式录入。把它们作为三个互不从属的种子，避免把第二、第三条误作修改。这里使用合成行情来验证公式可计算。

```powershell
& $py -X utf8 -m chainofalpha run --data runs/demo/market.csv --config examples/offline.json --strategy generation --replay examples/table5.jsonl --budget 3 --runs 1 --mine-only --output runs/check-table5
```

自定义 `.jsonl` 每行只写一个对象，包含 `factor_name`、`factor_expression`、`description`，优化步骤加 `reason`。公式最多三种不同字段，字段以美元符号开头，只能用[表 7 的 40 个函数](https://aclanthology.org/2026.findings-emnlp.506.pdf#page=15)。窗口为正整数，最多 504 日。程序不执行任意 Python 代码。窗口未满、零分母、非正数的对数等会产生缺测，模型不能用负向 `Ref` 访问未来。

## 怎样查结果

| 文件 | 读取方法 |
|---|---|
| `report.html`、`summary.json` | 先看图和摘要。多轮实验分别保存在 `run_01` 等子目录，根摘要汇总。|
| `history.jsonl`、`selected.json` | 每次尝试的种子、步数、公式、反馈、被拒原因和最终入选名单。|
| `config.json`、`manifest.json` | 实际生效的参数和数据校验值。校验值用于判断不同实验是否读到了同一份输入。|
| `model.txt`、`validation.csv` | 训练出的树模型，以及验证期每 10 轮的均方误差。|
| `predictions.csv`、`daily_ic.csv` | 测试期各股票的预测值及按日计算的预测指标。|
| `weights.csv`、`daily.csv` | 持仓权重及扣费后的逐日账本。收益记在持有区间终点。末日持仓按收盘估值，没有模拟强制清仓。|

## 迁移与检查

本机已建好独立环境。便携压缩包不包含 Python 环境、真实行情和原始数据归档。解压后先进入包含本 README 的目录，按下面步骤安装即可离线运行示例。真实行情可按[数据来源与转换说明](docs/experiment.md)另行获取，也可使用自己的 CSV。

换电脑时建议使用 Windows 64 位 Python 3.14。以下命令在**新项目副本**中创建 `.venv` 并安装锁定版本，不改系统 Python。其他支持 Python 3.12 及以上的环境可改用 `requirements-dev.txt` 解析本机可用版本，需重新跑测试。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-win-py314.lock
```

以下命令依次检查依赖、代码规则、排版和自动测试。检查排版时仅报告差异。

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\python.exe -X utf8 -m pytest -q tests -W error
```

论文作者为 Lang Cao，发表于 Findings of EMNLP 2026，第 10607–10623 页。这里依据正式论文从头实现，未找到能确认由作者发布的完整代码、推理记录和数据快照。

