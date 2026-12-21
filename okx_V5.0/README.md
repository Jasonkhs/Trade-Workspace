# OKX v5.0 · BTC 离线交易系统

按《交易系统规范 R3》实现的独立版本。以小时为决策周期，支持 BTC/USDT 现金现货与 USDT 线性永续。程序能接收本地数据、产生观点、规划仓位、独立审批、模拟成交、重建账目并生成只读看板。当前只开放本机回放、影子观察、纸面演练及已见样本研究。

## 第一次使用

1. **先看结果。** 解压缩后双击 [index.html](index.html)。无需安装软件。点开[两轮回放](evidence/cases/main/dashboard.html)，在“成交与账本”找 F1、F2 两笔成交。点 D1 可追溯到行情、订单和审批。
2. **重新跑一遍。** 本机装有 Python 3.12 或以上版本且可使用 `python.exe` 时，双击 [OKX-V5.cmd](OKX-V5.cmd)。它在 `runs` 下新建一个目录，结束后打开本次的 `dashboard.html`。默认演练只依赖 Python 标准库，无需登录、服务器或密钥。
3. **核对异常。** 打开[资金费反记](evidence/cases/funding-sign/dashboard.html)。本地余额为 999.73，独立模拟端为 999.67，差 0.06 USDT。系统标记账户待核、保留冻结并限制新增风险。浏览器中的查看、切换和筛选均不会改账。
4. **研究策略。** [BTC 小时现货报告](evidence/study/study.html)提供净值、回撤、三段验证、费用压力和逐笔成交。先读报告内的数据时点和适用范围。现货对照不能证明永续的实际成交、强平或账户安全。

如果只想查看交付快照，请保留 `index.html` 与同级 `evidence` 文件夹。快照不会自动更新。每次新运行的看板在其自己的目录内，历史报告不会跟随新的试验改变。

## 如何核对第 08 章

每张永续合约按 0.001 BTC 试算。给定价格 50,000、保护触发价 49,000，再加每 BTC 250 USDT 的压力成本，每张风险为 1.25 USDT。预算 12.50 USDT，第一轮可提议 10 张。所有参数仅供本地例题使用。

| 模拟时点 UTC | 发生了什么 | 持仓 / 在途 | 账户与保护 |
| --- | --- | --- | --- |
| 07:00:13 | D1 审批及临发复核通过，投递一笔 | 0 / 10 张 | 原抵押品 1,000 USDT |
| 07:00:15 | 第一笔成交 4 张 | 4 / 6 张 | 手续费 0.20，抵押品 999.80，保护 4 张 |
| 07:00:17 | 申请撤销后又成交 2 张 | 6 / 4 张 | 手续费 0.10，抵押品 999.70，保护 6 张 |
| 07:00:18 | 确认撤销余下 4 张 | 6 / 0 张 | 占用风险预算从 12.50 降至 7.50。释放的 5 不计收入 |
| 08:00:00 | 按给定结算事件扣资金费 | 6 / 0 张 | 6 × 0.001 × 50,000 × 0.0001 = 0.03 USDT |
| 08:00 后 | D2 读回实际账户，目标也为 6 张 | 6 / 0 张 | 账实相符，期末抵押品 999.67，现货现金 0，无补单 |

[本次决策、对账与来源表单](evidence/cases/main/monitor/forms.json) · [逐笔成交](evidence/cases/main/fills.json) · [账本分录](evidence/cases/main/ledger.json) · [19 个场景的预期与实测](evidence/cases/README.md)

## 自己运行

在资源管理器打开项目文件夹，单击地址栏，输入 `powershell` 后按回车。每次选择一条命令。一般命令自动创建新目录。使用 `--output` 时必须选择尚不存在的目录。

| 目的 | 在项目内执行 | 可核对的结果 |
| --- | --- | --- |
| 只生成，不打开浏览器 | `.\OKX-V5.cmd --no-open` | 两轮决策，一次模拟投递，两笔成交 |
| 现货买卖和永续空头保护 | `python -B run.py replay --scenario examples/multi_hour.json` | 五轮决策，五笔成交，最后空仓 |
| 演练未知订单 | `python -B run.py replay --fault timeout` | 用原客户号补查，保留冻结，不重发 |
| 对照无报价 | `python -B run.py replay --fault no-quote` | 零投递，零成交 |
| 只观察决策 | `python -B run.py replay --mode shadow` | 不投递委托 |
| 本地纸面模拟 | `python -B run.py replay --mode paper` | 使用隔离账户与模拟器 |
| 试运行合成研究 | `python -B run.py study` | 产生 720 根合成小时线的独立报告，未指定 Freqtrade 时注明未测 |
| 运行全部场景 | `python -B -X utf8 -m acceptance.verify_replays` | 每个分支一个独立目录，核对费用、保护、时序、对账及表单 |
| 运行完整验收 | `python -B -X utf8 verify.py` | 需 pytest 与 Ruff，检查测试、静态规则、格式、编号映射与源文件稳定性 |

### 从首笔成交续播

下列两行按顺序运行。第一次停在首笔成交，第二次核对原有状态再继续。若目录名已使用，请同时替换两行中的名字。

```powershell
python -B run.py replay --stop-after-first-fill --output runs/paused-01
python -B run.py resume runs/paused-01
```

检查点被改动、源代码变化或已完成时会拒绝续播。只有同一纯历史回放在证据完整、无锁且重新对账后才会处理未来小时。旧审批、未决委托和旧冻结不能据此恢复。纸面模式不自动恢复新增委托的权限。

### 自定义与数据接入

- 复制 [examples/multi_hour.json](examples/multi_hour.json)，在副本中修改时间、方向、目标量、盘口、到单延迟、撤单或保护事件。再用 `python -B run.py replay --scenario 副本文件名.json`。价格、金额和数量采用十进制字符串，时间用 UTC。详见[场景与归档说明](docs/replay.md)。
- 本机 Trade 工作区已有已发布开发库时，可用 `python -B run.py replay --scenario examples/ema_spot.json --history ../quant-data-engine/research.sqlite3`。[四轮实测](evidence/ema/dashboard.html)只从归档提取方向。50,000 的报价及成交条件另由合成场景给定。
- 可按[只读数据与独立对照说明](docs/data.md)研究已见的小时 CSV 或发布库。可选用本地装有 Freqtrade 2026.4 的独立 Python 做第二套撮合。严禁将未见样本混入开发归档。开发登记在 `runs/research-registry.sqlite3`，请保留登记簿及同次运行的冻结文件。
- Windows 提示找不到 Python 时，可直接浏览已有快照。若运行输出打不开，优先核对 Python 版本、目录可写性和路径长度。遇到异常请保留原目录，记录控制台显示的错误，不覆盖之前的输出。

## 验收范围与使用限制

- **工程。** 见[交付核验记录](docs/release.md)、[F07 场景与模块证据](evidence/verification/F07.md)及[复跑说明](acceptance/README.md)。38 个系统场景和 45 个模块用例有交叉，单独计数。故障测试通过表示系统识别并限制了该故障。
- **研究。** 本次 BTC 现货 EMA 12/48 在已见的 28,799 根小时线上有 540 对完整进出。统一口径净收益 +2.47%，同期按首尾开盘价买入持有 +123.91%，最大回撤 50.82%，费率翻倍后为 −46.43%。三段验证中两段亏损。归档发布时间均按收盘后 60 秒估计。未使用独立终审样本，策略保留为开发样例。
- **账户。** 未连接 OKX、Demo、实盘、账户 API、外部模型和真实通知。风险阈值、盘口和保护回执只在本地演练中生效。BTC 合约设置为本路径的 1–30 倍范围，未沿用另一版本的全仓草案或任何解冻许可。外部账户资格、风险章程与 11 类待决事项保留待批。

## 模块入口

| 范围 | 实现 | 说明 |
| --- | --- | --- |
| M01–M03 来源、发布、信号及研究 | [数据](v5/data/) · [策略](v5/strategy/) | [时点与版本](docs/data.md) |
| M04–M07 仓位、风控、执行及账本 | [交易核心](v5/trading/) | [账户与审批](docs/trading.md) |
| M08 时钟、撮合、模拟账户及回放 | [事件回放](v5/replay/) | [场景与续播](docs/replay.md) |
| M09 监控、告警及恢复治理 | [监控](v5/monitor/) | [看板操作](docs/dashboard.md) · [只读边界](docs/governance.md) |
| 命令与验收 | [命令入口](run.py) · [验收入口](verify.py) | [验收清单](acceptance/criteria.json) · [手算预期](acceptance/golden.json) |
