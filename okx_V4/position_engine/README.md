# BTC 仓位管理引擎

这是一个单策略、按小时决策的离线仓位管理系统，作为 OKX V4 的独立子系统运行。它接收 BTC 现金现货和 USDT 线性永续的信号与行情，计算固定风险仓位，由独立风控审查订单，再用模拟成交和现金流更新账本。第一次决策使用场景给出的期初账户，后续决策使用账本生成的账户快照。当前只使用合成账户与交易规则，不调用 OKX 下单接口。

## 运行

在 PowerShell 中先进入项目目录。此命令只切换当前终端所在的目录。

```powershell
Set-Location D:\Work\Trade\okx_V4\position_engine
```

用 Python 3.12 回放合成场景。运行依赖 Python 标准库。`--output` 将完整审计记录写到指定文件，已有同名文件会被覆盖。省略该参数即在终端显示结果。

```powershell
..\.venv\Scripts\python -B -m pme fixtures/scenario.json --check-expected --output replay.json
```

回放结果包含仓位计划、审批、模拟订单及成交事件、资金费和账户状态。先按 `decision_id` 查找一轮决策，再按 `order_intent_id` 对照订单、裁决与成交。`input_fingerprint`、`config_fingerprint` 和 `code_fingerprint` 分别是输入、配置和代码的内容摘要，可用于核对复跑条件。

完整算例会经历现货和永续开仓、两腿分别部分成交、一笔资金费、下一轮平仓。预期 6 笔成交，净值从 10,000 变为 9,999 USDT。可用下列命令复跑拒绝样例，查看 0.5 BTC 当前持仓加上 0.4 BTC 待确认挂单后，为什么新增 0.1 BTC 被拒绝。

```powershell
py -3.12 -m pme fixtures/rejected-pending.json --check-expected --output rejected-replay.json
```

## 接口与口径

- [机器可读契约](pme/schema.json) 和 [合成场景](fixtures/scenario.json) 使用 `pme.v1`。金额单位为 USDT，价格为 USDT/BTC，数量为现货 BTC 或永续合约张数。合约张数乘以合约乘数得到 BTC 数量。所有时间用 UTC，金额和数量在 JSON 中用十进制字符串表示。
- 每次决策只使用当时已经可用的数据。订单在模拟延迟之后才有资格撮合。事件有效时间决定成交和资金费的经济归属，入账时间决定该事实何时进入账户快照。
- 固定风险预算等于账户净值乘以配置中的风险比例。每单位的入场到止损距离决定风险预算可以买入多少，随后按显式产品配置分配，并检查资金、敞口、流动性和订单精度。风控基于取整后的订单和挂单再算一次。
- 对冲路径用正的现货权重和负的永续权重表示现货多头加永续空头。永续对冲腿须给出独立入场价和止损价，两腿权重的绝对值之和最多为 1。
- 现货现金和永续抵押品独立记账。账户总敞口是两条腿名义金额的绝对值之和除以净值。永续的设置杠杆影响保证金占用，账户总敞口由单独的风险限额约束。
- 样例使用显式的合成交易规则、逐仓参数和费率。真实交易所、保证金配置、风险限额及费率待确认。
- 回放中的清算基于适用规则和标记价。触发时输出仓位权益和维持保证金。行情或历史规则不足时记录无法验证并暂停新增风险，可信账户快照通过对账后可恢复。
- 回放场景的 `reconciliations` 可以显式提供可信对账快照，程序按快照的可用时间核对并公布结果。验收开关 `--check-expected` 会比对场景中的 `expected`，结果不一致时返回错误。
- 恢复时缺少原订单有效期的挂单仍参与风控，需明确确认后才重新进入撮合。已在模拟通道运行的订单在撤单确认前仍可部分成交。

## 复跑验收

在项目目录运行下列命令。测试使用合成数据并检查精确预期，Ruff 用于检查 Python 格式和代码质量。

```powershell
py -3.12 -m unittest discover -s tests -v
py -3.12 -m ruff check .
py -3.12 -m ruff format --check .
```

验收输入、手算预期、实测和产物见 [离线验收记录](results/acceptance.md)。

## 半凯利研究基准

`pme.research.evaluate` 用同一冻结输入比较全凯利、普通半凯利、稳健半凯利、固定风险和波动率目标的仓位参考值。参考值是净敞口除以账户净值。稳健半凯利先从预期收益中扣除估计误差，再取半凯利比例，并按净敞口、总敞口和 BTC 数量限制收紧。预测收益和波动率使用同一收益期限。

```powershell
py -3.12 -m unittest tests.test_research.ResearchTest.test_exact_frictionless_unconstrained_example -v
```

这条测试用合成预测和波动率核对各公式。样本外比较需要冻结预测、信号、交易规则、成本及执行假设，并在同一历史区间比较各仓位方法的收益和风险。
