# BTC 仓位管理引擎离线验收

验收日期为 2026 年 12 月 4 日。回放契约为 `pme.v1`。两个样例的输入、配置和代码指纹在对应输出中。

| 用例 | 输入与手算预期 | 实测 | 复跑入口 |
| --- | --- | --- | --- |
| 完整回放 | 净值 10,000 USDT；风险比例 1%；止损距离 500 USDT/BTC；两腿各分配一半。开仓应为 0.1 BTC 现货、10 张永续（0.1 BTC）。资金费扣 1 USDT 后平仓 | 四个订单意图获批，6 笔成交，最终持仓及挂单均为空，现货现金 8,000、永续抵押品 1,999、净值 9,999 USDT | `fixtures/scenario.json`、`test_replay.py` |
| 行情可用时间及成交延迟 | 10:00 行情到 10:00:03 才可读；10:00:02 不出单；10:00:04 可使用原版；10:05 的修订不影响早先决策。提交后的 1 秒内不得成交 | 早读无订单，修订前后早先计划相同，首次成交在 10:00:06，10:00:04.500 的行情未成交 | `test_replay.py`、`test_execution.py` |
| 挂单、对冲及双腿先后 | 0.5 BTC 持仓＋待确认的 0.4 BTC 买单＋拟买 0.1 BTC，应以最坏 1.0 BTC 对比限额 0.9 BTC | 拒绝，成交 0 笔，净值保持 15,000 USDT。补测两腿分别先成交、同腿反向挂单、现货库存限制、移除对冲、撤单确认前部分成交 | `fixtures/rejected-pending.json`、`test_risk_extremes.py`、`test_execution.py` |
| 杠杆与敞口 | 净值 1,000、永续名义金额 600 USDT，1 倍和 30 倍都应得到 0.6 倍总敞口及 1% 价格变动对应的 6 USDT 损益绝对值 | 总敞口和损益一致；初始保证金分别为 600、20 USDT。0、31 和超过档位上限的杠杆触发拒绝 | `test_ledger.py`、`test_risk_extremes.py` |
| 审批与账本 | 无有效审批、过期、数量或快照变化不得提交。重复事件不重复扣款；0.01 BTC × 10,000 × 1% = 1 USDT | 审批绑定和重复提交通过；多头付 1、空头收 1，手续费买卖两侧均为支出。资金费迟到时按结算生效时的持仓计算 | `test_execution.py`、`test_ledger.py` |
| 清算和恢复 | 逐仓多头 1 BTC，入场价 1,000，抵押 100，维持额 50。标记价 940 时仓位权益为 40。最新成交价为 1,050 | 标记价触发合成清算，权益 40 低于维持额 50；缺标记价或规则记录无法验证。回放确认补齐标记价后仍停机，直到可信快照完成对账才恢复。另测风险快照过期时有效平仓仍可获批 | `test_ledger.py`、`test_replay.py` |
| 重放及半凯利 | 重复输入应重建相同计划、审批、事件和净值。预测收益 2%、波动率 10%、估计误差 0.5%、误差扣减系数 1.5 | 回放一致。全凯利 2、普通半凯利 1、稳健半凯利 0.625、约束后 0.625。固定风险和波动率目标均为 0.2，单位为权益倍数 | `test_replay.py`、`test_research.py` |

## 复现命令

在项目根目录运行。两个回放命令将同名结果文件重写为当前代码的运行结果。

```powershell
py -3.12 -m pme fixtures/scenario.json --check-expected --output results/replay.json
py -3.12 -m pme fixtures/rejected-pending.json --check-expected --output results/rejected-replay.json
py -3.12 -m unittest discover -s tests -v
py -3.12 -m ruff check .
py -3.12 -m ruff format --check .
```

136 项自动化测试、Ruff 检查及格式检查通过。两个场景及其输出均通过 JSON Schema 校验。交付代码指纹为 `c1a4b9aeffe389eef7dd73fce2939dbf035ed1d9077741c3b3be9060ebd3f3f5`。

ZCode 独立静态核对四个实施包，确认过期风险快照、杠杆、手续费和恢复路径的修正。Codex 运行验收并补验乱序档位和终态缺估值，确认终态净值无法验证时验收会失败。

回放产物与日志见[允许结果](replay.json)、[拒绝结果](rejected-replay.json)、[研究算例](research-synthetic.json)和[测试输出](verification.txt)。

真实交易所的规则、逐仓参数、风险限额和费率待确认。半凯利、固定风险和波动率目标的历史样本外比较及账户接入另行验收。
