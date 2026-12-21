# ZCode 真实数据独立审查记录

## 证据与适用范围

本记录保存本任务实际 CLI 调用结果，不代表审查意见全部经协调者复核。审查发生在其他代理并行修改期间，文件行号和实现状态可能过时；GLM 正在复核当前实现。不得将旧快照缺口直接描述成最新代码缺陷，也不得据此宣称真实策略盈利。

ZCode 版本：0.18.0。初次直接运行单次 prompt 退出码 1，错误为无法定位 CLI ZCode Built-in Provider Config，查找了 `D:\zcode\resources\glm\provider\zcode-builtin.json` 和 `D:\config\provider\zcode-builtin.json`。实际安装路径为 `D:\zcode\resources\config\provider\zcode-builtin.json`。

只读检查安装包 `D:\zcode\resources\glm\zcode.cjs` 的 `prepareCliProviderRuntimeEnv` 启动代码，确认其显式读取 `ZCODE_BUILTIN_PROVIDER_CONFIG_FILE` 环境变量。这是安装实现支持的变量，未声称有公开网页文档。未读取 provider 配置内容或凭据；仅在子 PowerShell 进程设置现有文件路径。CLI 自身输出 Built-in updated revision=48 source=CDN，可能更新用户缓存；代理未修改业务文件。

## 可复现 Hi 探针

```powershell
$env:ZCODE_BUILTIN_PROVIDER_CONFIG_FILE = 'D:\zcode\resources\config\provider\zcode-builtin.json'
& 'D:\Nodejs\node.exe' 'D:\zcode\resources\glm\zcode.cjs' `
  --cwd 'D:\Work\Trade\crypto-factor-lab' `
  --mode plan `
  --disallowed-tools 'Bash,Edit' `
  --no-color --json `
  --prompt '只回复 Hi。不要调用任何工具，不要读取或写入文件。'
```

这里“no-tools”是提示明确禁止调用工具，同时移除 Bash/Edit；没有声称禁用全部工具或提供 OS 沙箱。CLI 帮助说明 `--prompt` 默认 yolo，因此显式指定 plan。

实际响应：`Hi`。退出码：0。Session：`sess_74a22b54-32b8-4014-a799-d564fa3ff259`。modelRequestCount：1；inputTokens：29778；outputTokens：79；totalTokens：29857；cacheReadTokens：1536。

## 审查运行

沿用相同环境变量、cwd、plan 和 Bash/Edit 禁用参数，以中文提示限定只读项目架构、交接、数据、配置及主流程文件，禁止读凭据/历史会话、外部 MCP、安装依赖、下单、写入和启动子代理。审查关注真实数据覆盖、PIT、资金费、历史币池、固定训练验证样本外切分、成本和延迟压力、基准及统计不确定性。

原进程最终结果已成功恢复收取，没有因等待而重复提交。退出码：0。Session：`sess_4bab4913-48e0-469c-b254-c8212bb130dd`。modelRequestCount：21；inputTokens：2101445；outputTokens：70360；totalTokens：2171805；cacheReadTokens：1923904；webFetchRequests/webSearchRequests：0。

以下完整保留模型最终文本。末尾“一年 OOS 的 Sharpe 标准误约 1”是模型未验证说法，**不是本项目计算结果或可直接采用的置信区间**。其“无测试”等判断也需针对当前版本复核。

## ZCode 原始最终结论

**审查口径**：纯静态阅读，未运行代码与测试；按任务要求未调用外部 MCP，故未读 AI Brain。阅读期间并行代理持续改动代码，行号以我最后一次读取为准。

**一、现状三分**

- 已有实现：PIT 先筛发布时间再取版本（`data/pit.py:96-113`）；bar_end 标签与整根日线延迟（`data/ingest.py:352-363`）；按 2022-09~12 数据冻结流动性名单并保留退市合约（`ingest.py:100-190`）；流动性池按 ADV 排序（`data/universe.py:241-259`）；因子显式停用；无市值时中性化与风险 size 降级；固定切分（`main.py:88-113`）；配置哈希冻结；成本×2 与延迟+1（`backtest/scenarios.py:57-68`）。
- 缺口：回测与压力场景只有全样本指标，无 OOS 段净值（`main.py:267-297,461-633`）；基准只有全期（`main.py:658-674`）；回测指标无置信区间（`backtest/metrics.py:27-78`）；质量检查无门槛（`ingest.py:461-480`）；池类型与停用因子只写入 meta.json，报告正文不显示。
- 未验证：真实数据路径、流动性名单、停用因子、固定切分、冻结、成本×2/延迟+1 均无测试。

**二、三项风险**

1. **资金费被折算后低估**：`data/ingest.py:311-317` 把每次结算费率乘以 interval/8，结算端对同一列直接求和（`backtest/helpers.py:229`）。若归档费率是每次结算的实际值，4h 合约低估 50%，1h 低 87.5%；缺失事件记零（`helpers.py:230`）。交接说明 `public-data-handoff.md:29` 写“仅接受 8h”，与代码不符。
   验收：取全部非 8h 合约的标的日，核对逐事件原始费率之和等于账本所用日费率；手算一笔持仓一个调仓周的资金费并与 `ledger.funding_pnl` 对平；补 4h 回归测试。
2. **退市结算与名单流失**：结算价取末根收盘减 1%（`backtest/engine.py:233-241`），不是交易所真实结算价，零回收敏感性未见实现；归档枚举是否仍含已下架合约，代码无法证明（`data/archive.py:246-268`）；等权基准对退市标的直接除名（`main.py:670-672`）；名单固定 30 个、只减不补，2025 年截面宽度未知。
   验收：逐年披露退市数、跌破 ADV 门槛数、各决策日可选标的中位数，OOS 中位数低于 20 判“宽度不足”；每个退市持仓恰有一条结算记录；跑零回收敏感性并单列 OOS 差值；与独立名单核对 2022 底永续数量。
3. **OOS 未隔离且无不确定性**：时序质量检查 `strictly_later_than_signal` 恒真（`ingest.py:461-479`）；冻结只是首跑绊线，首跑即显示 2025 结果，且未绑定数据指纹和代码版本（`main.py:695-702`）；分段指标只有 IC（`main.py:267-297`）。
   验收：开发运行强制 `eval_end≤2024-12-31`；OOS 单独一次性运行，记录配置哈希、bundle 指纹和运行次数；按段输出成本后收益、Sharpe、回撤和区块自助法 95% 区间；区间含 0 只能写“无法区分于零”。

**三、验收条件**（阈值均为建议值）

1. 覆盖：三段各不少于 300 个决策日；缺月、缺口、OHLC 异常逐项列出并设上限，超限中止。
2. 时序：抽样核对 `date=T` 的行等于 `open_time=T−1d` 的原始 K 线；删除或扰动 `available_at>T` 的行后，T 日分数、名单、成交不变。
3. 名单与因子：报告正文写明“流动性池，非市值池”和停用清单；`market/unlocks` 为空时对应因子必须在清单中。BTC 口径与注释不符：`ingest.py:160-162` 只在 BTC 不在前 30 时才追加，需定口径并加测试。
4. 压力：成本×2、延迟+1 覆盖冻结主模型并单列 OOS；同一组成交下费用与冲击恰为 2 倍，成交日减决策日恰多 1 天。
5. 基准：BTC 买入持有、等权名单、三条基线，与策略同期、同成本口径。
6. 结论：只判“通过/未通过/证据不足”。一年 OOS 的 Sharpe 标准误约 1，现有证据只支持合成数据下的工程正确性，不得宣称盈利。
