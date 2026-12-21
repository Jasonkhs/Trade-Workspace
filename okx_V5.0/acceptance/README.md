# 离线验收基准

- [criteria.json](criteria.json) 来自用户提供的 R3 第 04、09 章和模块表格。system 的 38 项与 modules 的 45 项有交叉，分别核对，不能相加充当测试总数。gates 定义 G0–G6 所需证据，pending 为 F11 待定事项。
- [golden.json](golden.json) 为程序实现前独立固定的手算结果，供验收比较。测试允许读取它。回放、撮合、独立模拟账户和账本都不得读取预期来生成输出。第 08 章示例的金额精确到十进制，统一口径现货对照另按绝对误差 1e-8。故障副本每次只改一项。

## 事前范围

F01 仅考察工程假设。相同版本和时点能否重建相同结果，改变一项条件能否触发对应拦截。任何重复入账、错时引用、无审批发送、隐藏差异或漏掉未决单均阻断相关流程。基准为第 08 章手算、独立逐笔证据与同信号现货对照。只重复验证既定逻辑，不搜索盈利参数。验证范围限 BTC/USDT 小时现货和 BTC-USDT-SWAP 小时永续。未申请策略入选，未分配未见样本与实盘风险预算。

F02 的已见开发输入如下。归档缺真实接收时刻，须显式采用且标注估计延迟。其余模拟数据与报价须单列，禁止作为实录。

| 输入 | SHA-256 | 用途 |
| --- | --- | --- |
| 交易系统规范-R3.zip | 5a8c3a2e2f206c8e98b12ca7327ef09898b6f396ac63ea8964b8c67a9774bb86 | 需求与手算 |
| quant-data-engine/research.sqlite3 | c7a93ee00034ee54f7000c33243b43d8f861b4517e5b8031c677fa0265074196 | 只读 2026-08-19 至 08-26 UTC 已发布的 BTC 小时切片 |
| okx_V4.2/data/2026-11-17/spot_1200d_1H/BTC-USDT_1H.csv | 10cc59fb11c7b8cc0053ad1e8e547244a1ec07ad000cb4094366dc9e33797efe | 只读已见开发数据，BTC 现货持有或空仓，独立撮合对照 |

F05 只在本地模拟器使用明确标出的合成参数。初始永续抵押品 1000 USDT、每张 0.001 BTC、计划损失预算 12.50 USDT、额外压力成本 250 USDT/BTC 与单边费用 0.1% 限第 08 章合成样例。其他路径单列假设。用户未签署任何新账户、写入、自动恢复或扩容权限。未批项不得解释为零成本或不限额。

## 复验入口

在项目根目录运行，所有输出使用新的时间戳目录。首次执行后可保留整个目录作为核验依据。

| 命令 | 检查内容及结果位置 |
| --- | --- |
| `python -B -X utf8 verify.py` | 运行 Ruff 和全部 pytest 测试，检查用例标识、测试期间文件是否变动。查看 runs/verify-…/F07.md 和 result.json。没有关联测试时返回非零。 |
| `python -B -X utf8 -m acceptance.verify_replays` | 保留多次独立回放。使用预先固定的手算结果核对两轮主路径，用不同的故障、断点和模式复测。查看 runs/cases-…/README.md。仅检验业务记录时可加 `--no-dashboard`，该次不计看板与表单验收。 |
| `python -B -X utf8 -m acceptance.verify_slice` | 仅在原 Trade 工作区可用。先核对原文件指纹，再逐项比较已发布的 BTC 行情和 okx_v1 下两份原始 CSV，并独立核对样本协方差。查看 runs/slice-…/F02.json。 |
| `python -B -X utf8 -m acceptance.verify_study runs/v5-btc-28799 --original` | 按预先选定的 EMA 12/48 及 60 秒归档假设，逐截点独立重算信号、成交、费用和净值。逐行对比长样本 CSV。需完整工作区原件。 |
| `python -B -X utf8 -m acceptance.verify_study runs/v5-published-168` | 对 168 根开发样本和已有双引擎对照作同口径复核。输出在新的 runs/study-check-…/review.json。 |

F07 的“断言通过”对应已执行的测试函数，仍需核实分支是否覆盖该编号的全部条件。没有真实账户、终审和实盘阶段的通过结论。脚本只从本地文件读取，不向外部发送任何数据。

## 完整研究复跑

在原 Trade 工作区的 okx_V5.0 下执行。长样本和发布库均为已见开发归档。使用已有 Freqtrade 2026.4 环境，指定独立输出目录。重新运行时修改两个目录名，保留此前证据。

```powershell
$ft = "C:/Users/jason/AppData/Local/Programs/Python/Python312/python.exe"
python -B -X utf8 run.py study --source ../okx_V4.2/data/2026-11-17/spot_1200d_1H/BTC-USDT_1H.csv --start 2023-08-04T22:00:00Z --end 2026-11-16T21:00:00Z --fee-rate 0.0006 --freqtrade-python $ft --output runs/review-long-01
python -B -X utf8 -m acceptance.verify_study runs/review-long-01 --original
python -B -X utf8 run.py study --source ../quant-data-engine/research.sqlite3 --start 2026-08-19T00:00:00Z --end 2026-08-26T00:00:00Z --fee-rate 0.001 --freqtrade-python $ft --output runs/review-slice-01
python -B -X utf8 -m acceptance.verify_study runs/review-slice-01
```

原件不随包分发。只用压缩包可直接看[研究快照](../evidence/study/study.html)及[独立算术检查](../evidence/study/review.json)，或用 `python -B run.py study` 运行合成研究。核验脚本不能把没有实际原生成交的结果算作双引擎通过。完整范围和已知限制见[交付核验](../docs/release.md)。
