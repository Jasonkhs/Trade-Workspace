# M09 运行证据与治理

M09 对指定的一次已完成离线回放做只读核验。它没有审批、下单、改账、通知外部或解除冻结的入口。开发样例的收益和操作权限分别评估。

## 交接给看板

```python
from pathlib import Path
from v5.monitor.audit import load_monitor, MonitorError
from v5.monitor.forms import write_forms

directory = Path("runs/example")
model = load_monitor(directory)
form_path = write_forms(directory, model)
```

`load_monitor(directory, *, as_of=None, connected=True)` 校验 `integrity.json`、文件字节指纹、输入指纹、事件链、身份与业务关联，返回 JSON 兼容字典。只接受本次运行的文件清单，不跨目录补数据。完整性错误、运行未完成、缺事实文件或混跑抛出 `MonitorError`（继承 ValueError），错误文本只保留检查部位。界面应报告“未接入”或“证据未通过核验”，不要填充默认值。

- `summary, rounds, fills, ledger, equity, costs, state, manifest, backtest` 结构与 [回放接口](replay.md) 一致，仅公开监控所需的业务字段。`events` 为同一版本的事件列表，`body` 保留绑定决策的业务证据。仅展示脱敏模型，不在 HTML 嵌入本地原始日志。
- `health` 含 `status`（historical、attention、blocked）、`as_of`、`last_success_at`、`last_heartbeat_at`、`historical`、`reasons`（原因代码列表）、`execution_authorized`（始终 False）、`metrics`（指标名至测量结果的字典）。离线回放始终展示历史值。无额外时刻时以回放终点为准，断线时只保留此前最后可核实值。
- `sources` 为 M01 到 M08 的字典，每项含 `status`（historical 或 disconnected）、`last_success_at`、`event_count`、`fingerprint`（最后一条事件的指纹）。未接入模块的时间和指纹均为 None。
- `alerts` 为列表。每项含 `incident_id, severity, reason, at, count`。告警级别为 warning 或 critical。只使用内部模拟收件箱，不发送真实消息。`gates` 为 G0 至 G6 的映射，每项含 `status, reason`。
- `forms` 为 F04、F05、F06、F08、F09、F10、F11 的映射，含本次运行及证据引用。F07 由独立验证流程管理。F01–F03 归属单独的研究与数据流程。
- `write_forms(directory, model)` 仅写入同一次运行的 `monitor/forms.json`。若文件内容一致，返回原路径。若已有不同内容、审计无法写入或身份不符，报告错误，禁止覆盖与自动放行。历史保护、订单和账本不会被该操作修改。

## 事实与时钟

- 回放清单只支持离线的 sim-A。核验清单中的固定文件、源清单内容指纹、参数、输入、原始事件链与业务审计链、检查点、各轮可得时刻、决策和审批、分录、净值与末次对账引用。完整性比较不能证明持有人身份，不能代替签批。M09 不访问清单列出的历史行情原路径。读取数据库文件仅用于比对字节摘要。
- 数据错误、身份混用与事后改写会拒绝加载。场景本身故意注入的账实差异会按事实保留，并生成待核验事件。F10 同时列出双方的原始引用、消费值或摘要、首个差异与动作。若某段没有消费证据，状态为 `not_observed`。合成观点不声称读取过可训练模型的输入。
- 观察时间采用独立传入的 UTC 字符串，默认是回放终点。导出画面的生成时刻不能刷新历史证据。按样例的 F05，心跳年龄达到 10 秒或时钟偏差绝对值超过 500 毫秒时，报告阻断与备用通道提议。不具备限额、磁盘可用量或积压证据时标为无法评估。接收、确认、解决分别记录。离线收件箱没有外部投递出口。
- `SimulatedInbox.notify` 按运行身份、来源、问题、事故和严重度分组，原始索引仍保留每一次到达。通过 `deliver` 和 `acknowledge` 分别记录送达和已读。系统不自动生成操作人确认。模拟发送故障将留下备用通道提议和收件箱状态。
- `write_forms` 会从原目录重新核验后创建不可覆盖的历史原件。后续观察时刻或当前断线形成的读数仅供界面显示，保留原始时点表单。写入失败不改变业务事实及执行权限。凭据类字段、调试内容和本地路径不出监控边界。源库和回放原始文件的访问、保留和备份策略另待批准。

## 恢复、回滚与退役

`v5.monitor.governance.evaluate_recovery(incident, evidence, policy)` 是隔离演练函数。只有标明 4.2 版本的新临时网络故障，且账户、环境、运行、事件、版本与审批均一致，才可能产生受限观察提议。需要逐项提供数据连续、时钟、告警、唯一写入者、审计、普通单、成交、保护、费用、余额、完整记录、匹配时点与无旧锁证据。审批要有签发人和事件编号，检查有效期、冷却期、观测窗口与降额。事件复发、旧确认、无核对结果、未知单、外部干预、保护缺口和资金费不一致都会列出复核原因。5.0 不继承此演练授权。

`evaluate_rollback(before, after)` 对比同一运行两个截面的锁、成交、费用相关分录、资金费与保护变化，并列出新增迟到成交。核验不完整会阻止观察提议。`evaluate_retirement(snapshot)` 要求已停用、写权限收回、仓位和普通委托与保护核清、费用结清、账实匹配及交班归档确认。返回建议不更新任何执行状态。

F04 到 F06、F08 到 F11 对应回放事实和待核验事项。G0–G3 仍需项目及策略独立证据，G4 仅离线软件演练。G5 未授权，G6 关闭。模拟模型、通知回执和分阶段建议都不能解冻、代签、补发旧小时意图或获准进入账户。

## 复验

在 v5.0 根目录运行 `python -B -m pytest -p no:cacheprovider -q tests/test_monitor_governance.py tests/test_monitor_governance_recovery.py`。完整资格演练样本和逐项删证测试在第二个文件。第一个文件使用真实的本地 M08 回放与临时故障文件，独立核对监控端不写交易事实。运行检查点测试期间不要同时变更源码，系统会核对暂停时的完整版本。

