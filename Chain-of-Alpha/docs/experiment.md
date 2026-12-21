# 中证 500 回放与中证 1000 公式核对

[运行说明](../README.md) · [方法与手算](method.md) · [正式论文](https://aclanthology.org/2026.findings-emnlp.506/) · [当日收盘报告](../runs/csi500-close/report.html) · [次日收盘报告](../runs/csi500-next-close/report.html)

## 实际结果

**本次没有复现出论文报告的收益。** 这次用公开行情验证了从提案、选因子到预测、扣费回测的全过程。中证 500 的 12 条提案里有 8 条通过筛选，组合在测试期的平均排名相关系数为负。延迟一天成交也没有给出稳定跑赢基准的证据。

测试期从 2022-01-04 收盘到 2025-06-30 收盘。基准为同一行情包的中证 500 指数收盘价（SH000905）。两组实验共用逐项相同的模型和预测，区别在成交时点。

| 指标 | 当日收盘成交 | 次日收盘成交 |
|---|---:|---:|
| 扣费后期末净值，起点 1 | 0.725454 | 0.808258 |
| 扣费后累计收益 | −27.45% | −19.17% |
| 指数累计收益 | −19.57% | −19.57% |
| 组合累计收益减指数累计收益 | −7.89 个百分点 | +0.39 个百分点 |
| 组合最大回撤 | −43.54% | −39.20% |
| 算术年化收益 AR | −6.78% | −3.48% |
| 年化超额收益 | −2.73% | +0.57% |
| 组合 IR | −0.286 | −0.145 |
| 超额 IR | −0.326 | +0.071 |
| 存在持仓报价缺失的持有期数 | 83 | 77 |

所有差值从未四舍五入的原始数值计算。净值逐日连乘。年化收益是日均收益乘 252，年化超额按每日净收益减去指数收益计算。账本中的 `excess_nav` 将每日收益差复利累乘，既不同于两条期末净值相减，也不同于两条净值相除。

**为什么不能把 +0.39 个百分点解释为选股能力。** 在 1 月 4 日至 5 日的首个持有期，延迟组还没有可以成交的信号，持有现金，指数则下跌 1.792%。若从 1 月 5 日收盘同时把组合和指数重新设为 1，余下 841 个持有期内延迟组收益为 −19.17%，指数为 −18.10%，组合落后 1.07 个百分点。这是对原账本起点的敏感性检查，未修改选股、费用或训练。本研究没有模拟涨跌停排队、冲击成本、逐笔成交或实际退市清算。

- [当日账本](../runs/csi500-close/daily.csv) 与 [次日账本](../runs/csi500-next-close/daily.csv) 按区间结束日记账。共有 843 个交易日、842 个持有期，首个记账日为 2022-01-05。末日按收盘估值，不另收强制清仓费。
- 目标股票数按可排名的股票数取前 10% 并向下取整。首次建仓后，每侧每日最多更换目标数的十分之一，向下取整且至少一只。原持仓价格漂移后再平衡，按实际买入金额收取 0.03%，按卖出金额收取 0.1%。当日收盘组假定完整行情已知且仍能以该收盘价成交，现实中可能无法执行。
- 股票没有报价或成交量为零时无法交易。暂缺报价的持仓按最近已知价格估值，恢复时反映价格变化。末日持仓缺少估值时程序报错。限额、退池和冻结可能让持仓数偏离目标。当日组全程达到目标数，延迟组有 6 天多一只、6 天少一至四只，每次不足只持续一天。

## 因子是怎样选出来的

按[论文第 5 节和附录 D](https://aclanthology.org/2026.findings-emnlp.506.pdf#page=6)划分中证样本。训练区间 2010–2019，验证区间 2020–2021。未来收益跨度为十个交易日。各段末尾尚未兑现的标签分别去掉。挖掘阶段可以看到训练和验证两段的历史统计，所以验证期也参与了研究决策。

1. 在这次会话中，Codex 根据截至 2021 年底的聚合反馈逐条拟定四个种子，每个再改两次，形成[12 条固定提案](../examples/csi500_feedback.jsonl)。每条修改保留依据。先用只包含 2010–2021 年行情的独立 CSV 筛选并冻结[配置](../examples/csi500_replay.json)和公式，再接入 2022 年后的行情。程序用 `replay` 重放。配置中的模型名是保留参数，本次没有调用付费模型。
2. 例如“窄幅交易”的 RankIC 为 0.05722，仍因多样性只有 0.13237 而落选。“相对振幅收缩”的 RankICIR 为 0.19939，按未舍入的数值低于 0.2。不能根据显示为 0.20 的近似值判定通过。详见[全部筛选记录](../runs/selection-2021/history.jsonl)。
3. 满足四项门槛的公式按 RankIC 降序排列，依次为编号 8、4、10、1、12、2、11、9。[名单](../runs/selection-2021/selected.json)与两次全期回放的名单逐字节一致。LightGBM 使用 1,132,828 条训练样本和 237,076 条验证样本，最后可用信号日分别为 2019-12-17、2021-12-17。[验证误差](../runs/csi500-close/validation.csv)每 10 轮检查一次，第 70 轮最优，均方误差 0.00876326，第 270 轮停止。

**理解负的排名相关性。** 组合模型拟合的是跨日期、跨股票汇总的十日收益均方误差。这个目标不保证每天的股票排名正确。验证期平均 RankIC 约为 +0.01737，测试期为 −0.02954，IC 为 −0.01148，RankICIR 为 −0.24097。按[每日记录](../runs/csi500-close/daily_ic.csv)分年看，方向并不稳定。

| 信号日期 | 标签完整且可比较的天数 | 平均 RankIC |
|---|---:|---:|
| 2022 年 | 242 | −0.00666 |
| 2023 年 | 242 | −0.04852 |
| 2024 年 | 242 | −0.05223 |
| 2025 年上半年 | 107 | +0.01293 |

测试期共 420,275 条股票预测，414,887 条有可比较的未来收益，共 833 个有效日。最后十个交易日仍可产生预测，但未来标签尚未兑现。独立核对使用原始 CSV 另算 8 条公式及十日收益，按导出的模型逐树计算，全部预测的最大绝对差为 0，逐日 IC 和 RankIC 的差异小于 2 × 10⁻¹⁶。未根据测试结果反转因子或重新挑选公式。

**更正记录。** 首次测试后发现，目标只数回升时，旧版先计算了换出只数，再限制实际买入数量，可能让组合长期少持。现按每日限额先补缺额，再安排替换，同时修正冻结时浮点残差引起的极小挂仓。两组回测已用相同模型、相同预测重新执行。表中只列更正后的结果。测试期已经看过，这次重跑不能算一份新的独立样本。另按逐日买卖、费率、毛收益与指数重建两组账本，净值等字段的最大绝对误差小于 2 × 10⁻¹⁵。

## 用中证 1000 核对论文表 5

[原表三条公式](../examples/table5.jsonl)与上面的 12 条自拟提案分开计算。这里在中证 1000 上只做筛选，不训练组合，不将未达标公式反号。使用 2015-06-30 至 2021-12-31 的可用区间。每个交易日在归档里都有 1,000 个登记成员，实际有报价的股票可能较少。

| 按表 5 顺序 | 有效日 | RankIC | RankICIR | 筛选 |
|---|---:|---:|---:|---|
| VWAP_Stability_Enhance | 1,563 | −0.01540 | −0.14948 | 强度、稳定性未通过 |
| Volume_Adjusted_Mean_Corr | 1,559 | −0.04212 | −0.56306 | 强度、稳定性未通过 |
| VWAP_Flow_Variance_Optimization | 1,563 | +0.07604 | +0.75640 | 通过 |

结果见[报告](../runs/table5-csi1000-full-membership/report.html)和[逐条分数](../runs/table5-csi1000-full-membership/history.jsonl)。归档的[中证 1000 成分数量](../runs/table5-csi1000-full-membership/constituent-counts.csv)从 2014-10-31 才出现非零值，早期只记了 3 个成员，随后 21 个交易日记了 1,002 个。为避免把这一段当成完整股票池，核对从 2015-06-30 开始。使用了 1,587 个交易日、2,146 只历史股票、2,896,056 条行情，其中 1,513,218 条在池。73,782 个在池股票日无完整报价。量额与均价校验未通过的 536 行保留开高低收和量，成交额与均价均留空，其中 243 行在池。[数据检查明细](../runs/table5-csi1000-full-membership/data-quality.json)列出示例。样本期间、价格归一化和字段单位都会影响这些公式，不能把本表当作原论文表格的精确复现。

## 行情来源与局限

采用 [Qlib 脚本说明](https://github.com/microsoft/qlib/blob/main/scripts/README.md)提及的第三方 [investment_data](https://github.com/chenditc/investment_data) 所发布的 [2026-12-17 快照](https://github.com/chenditc/investment_data/releases/tag/2026-12-17)。公开快照可能含事后更正，无法证明每个字段在历史当日已经可得。作者实验的完整原始快照、模型请求及返回记录均未取得。本项目用独立 Python 代码实现读数、公式与组合计算，没有调用 Qlib 回测引擎。

- 该包沿用来源的归一化价格，成交量乘以 100，成交额乘以 1,000。只对这个数据源做上述转换。自行提供的 CSV 直接使用[列说明](../README.md)中的单位。
- 中证 500 数据覆盖 2010-01-04 至 2025-06-30 的 3,760 个交易日，历次成分共 1,595 只。CSV 有 4,913,382 行，保留池外历史供滚动窗口和退池后估值。按历史成分区间入池并有报价的共 1,824,901 行。55,377 个在池股票日没有完整报价，原因不能一概认定为停牌。详见[数据检查](../runs/csi500-close/data-quality.json)。
- [中证 500 逐日成分数量](../runs/csi500-close/constituent-counts.csv)中，3,482 天有 500 个成员，2023-12-29 至 2025-02-27 共 278 天登记了 501 个成员。按源数据保留，未为凑整数删除股票。

## 如何重复实验

以下 PowerShell 命令均在项目根目录执行。先按[环境说明](../README.md)准备项目内 Python。命令需要未使用过的输出目录和文件名。第一次在本机复核中证 500 时可以直接使用已有 CSV，跳过获取与转换行情。压缩包仅包含代码、示例、报告和研究结果，另备 Python 环境及真实行情。

```powershell
$py = '.\.venv\Scripts\python.exe'
$market = 'data/csi500.csv'
$archive = 'data/public-2026-12-17/qlib_bin.tar.gz'
```

**需要重建数据时**，从[指定发布页](https://github.com/chenditc/investment_data/releases/tag/2026-12-17)取得 `qlib_bin.tar.gz`，放在上面指定的路径。归档大小 575,918,030 字节，转换程序默认检查此版 SHA-256。不要直接把其他来源的文件改名替代。以下命令只需在重建时运行。

```powershell
$market = 'data/rebuilt.csv'
& $py -X utf8 -m chainofalpha.convert_qlib --archive $archive --index csi500 --start 2010-01-01 --end 2025-06-30 --output $market
```

**中证 500 两种成交时点**。两条命令共用行情和提案，第二条使用延迟为 1 的配置。单次运行可能需要数分钟。默认不连接外部模型。

```powershell
& $py -X utf8 -m chainofalpha run --data $market --config examples/csi500_replay.json --replay examples/csi500_feedback.jsonl --output runs/recheck-close
& $py -X utf8 -m chainofalpha run --data $market --config runs/csi500-next-close/config.json --replay examples/csi500_feedback.jsonl --output runs/recheck-next-close
```

**独立检查筛选期**。可选步骤，需要同一归档。先生成截止 2021 年的行情，加入 `--mine-only` 筛选，再比对是否与全期完整运行相同。

```powershell
& $py -X utf8 -m chainofalpha.convert_qlib --archive $archive --index csi500 --start 2010-01-01 --end 2021-12-31 --output data/csi500-check.csv
& $py -X utf8 -m chainofalpha run --data data/csi500-check.csv --config examples/csi500_replay.json --replay examples/csi500_feedback.jsonl --mine-only --output runs/recheck-selection
Get-FileHash -Algorithm SHA256 -Path runs/recheck-selection/selected.json,runs/recheck-close/selected.json,runs/recheck-next-close/selected.json
```

**中证 1000 表 5**。在生成模式下把三条公式分别视作独立种子。

```powershell
& $py -X utf8 -m chainofalpha.convert_qlib --archive $archive --index csi1000 --start 2015-06-30 --end 2021-12-31 --output data/csi1000-check.csv
& $py -X utf8 -m chainofalpha run --data data/csi1000-check.csv --config runs/table5-csi1000-full-membership/config.json --replay examples/table5.jsonl --strategy generation --budget 3 --runs 1 --mine-only --output runs/check-csi1000
```

### 本次使用的 SHA-256

哈希相同意味着文件内容逐字节一致。不同平台、库版本、文件换行方式可能改变哈希，跨机器时还应核对数值。全期模型与预测两组一致。具体参数和训练信息在[生效配置](../runs/csi500-close/config.json)、[输入清单](../runs/csi500-close/manifest.json)和[摘要](../runs/csi500-close/summary.json)中。

| 文件 | SHA-256 |
|---|---|
| 公开归档 | `0131fd2ee2089075315e7514fa07af64da6fe86d006cb147a02a59c69947ac21` |
| 中证 500 全期 CSV | `afabd49a4fecb1d4747ac74db6e8b48decc1505d8c56b682de93dc70aa62280c` |
| 中证 500 提案 | `07e6da31a5354ff2a27a14ac6827b645bbf0423260ba12f9c75b7f2cd2c30247` |
| 中证 500 回放配置 | `06f29d5c0e3c8f49c51e3feec8fc10186398a20dccd8ae622ad0169293591a08` |
| 筛选记录 history.jsonl | `94d4b5af05c983d5cb38c8cdd1dbd59bdf9adcd836fac10e023711989e184010` |
| 入选名单 selected.json | `91c7239c62ea0779bd7b8a409e40b0a7c4d83eaf672ffa619deaa78c0930ef0e` |
| 组合模型 model.txt | `c67ac341b0730c7f655298d7998135d02dcccbe394e703bb5a93b16c19d1ce02` |
| 股票预测 predictions.csv | `69de2f30f7d4fd52cc6febe579364be3cbaebbbf0307ec0ca072a65e16b19ffe` |

原论文规模的三次独立大模型实验、标普 500 全量实验及实盘交易均未执行。在线接口用本机模拟响应做了功能和异常测试，实际模型能否访问、输出质量和费用取决于所选部署。
