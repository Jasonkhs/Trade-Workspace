# 路线 C `C-P4A` 外层失败归档与 Codex 独立审计记录

> **强制声明**：历史仿真，非当年实录，不构成实盘可交易证明（`SIMULATION_ONLY`，`strict_access = 0`，存在不可消除的 2026 幸存者偏差）。

## 一、最终冻结状态

| 项目 | 最终状态 |
|---|---|
| `OUTER_RESEARCH_VERDICT` | `ARCHIVE_C_OUTER_FAIL` |
| `WINNER_CANDIDATE_ID` | `null`（`C05` 正式淘汰） |
| `M_C_INNER` | `5 / 5`（冻结） |
| `M_C_OUTER` | `1 / 1`（一次性预算已耗尽，严禁重跑或二次调参） |
| `TRACK_B_ELIGIBLE` | `false`（不具备启动 Track B 前向纸面实录资格） |
| `LIVE_TRADING_ALLOWED` | `false` |
| `MF_SERIES_STATUS` | `ARCHIVE_I05`（`M = 71`，192 项 `v3.seal verify` 全过，未触碰） |
| `buffer` / `forward` / `custody` / 其余 54 标的 | 保持封存未触碰 |
| Codex 端到端工程审计裁决 | `NEEDS_MODIFICATION`（1 项 P1 流程控制缺陷 + 3 项 P2 核验器增强项；研究结论与全部数值 100% 确认无误） |

## 二、协议、时间锚与证据指纹

- 签发协议：`protocol/F02-C.json`（SHA-256: `c1d091c43836b6ff67215e951356aa4b19c9be8177eac8dc76920d1d994c3273`）
- 开封前预冻结 Git 快照：`8b10977728fc25773ad1dba8fa457bc7c8d9d3c6`
- 第三方外部时间锚：`evidence/c_p4a/F02-C.tsr`（DigiCert RFC 3161 TSA，SHA-256: `af7c0457698635158aa1601cb88b3f5badac4c55f9e9de202602b828bbc9e8e1`，`genTime = 2026-12-28T14:36:44Z`，Codex 离线 CMS RSA 签名与 `DigiCert Trusted Root G4` 根链验证通过）
- 外层结果清单：`evidence/c_p4a/SHA256SUMS.txt`（SHA-256: `de1cea28deef8826535ce7eda70cde88c7bd58075b7b58c9a67c7310f76142c8`）
- 外层小时面板行哈希：`c5d02a2a015b80b6b79d9ecab5cd95b77dc91e34b31ac37da59c2141628b2280`（161,976 网格；唯一不完整小时为 `SUI-USDT 2026-11-19T15:00:00Z`，59 根分钟线，`NULL` 保留无填价）
- 外层调仓切片行哈希：`d230c3eb830554913fa487127631b2126e16389b0e426898269f6faa3234252b`

## 三、`C05` 外层核心数据摘要（`2025-11-21` 至 `2026-12-23`，397 天）

| 标的 / 档位 | 净年化 | 累计净收益 | 小时最大回撤 | 日均总换手 | 年化夏普 | PSR (vs 0% / vs 4%) |
|---|---:|---:|---:|---:|---:|---|
| `C05` `1x` (10 bps) | `+3.42%` | `+3.72%` | `6.30%` | `1.25%` | `0.569` | `0.7242 / 0.4757` |
| `C05` `2x` (20 bps) | `+2.95%` | `+3.21%` | `6.38%` | `1.25%` | `0.495` | `0.6975 / 0.4456` |
| `C05` `3x` (30 bps) | `+2.48%` | `+2.70%` | `6.46%` | `1.25%` | `0.421` | — |
| `Drop-Top-1 (OKB)` `1x / 2x` | `-3.50% / -3.91%` | `-3.81% / -4.24%` | `6.70% / 6.97%` | — | — | — |
| `USDT_CASH_4PCT` | `+4.00%` | `+4.36%` | `0.00%` | — | — | — |
| `BTC_SPOT_BUY_AND_HOLD` | `-41.91%` | `-44.61%` | `57.68%` | — | — | — |
| `INVESTABLE_17SPOT_EQUAL_WEIGHT` | `-46.42%` | `-49.27%` | `59.50%` | — | — | — |

未通过的 5 项事前硬门禁：`net_ann_1x_gt_4pct`、`net_ann_2x_gt_4pct`、`2x_beats_cash_4pct`（2x 落后 4% 现金 `-1.15` 个百分点）、`drop_top1_1x_gt_4pct`、`drop_top1_2x_gt_4pct`。此外，正收益集中度显著上升（Top-3 `OKB/TRX/UNI` 占总正 PnL `96.80%`，`HHI = 0.3387`），且熊市分钟成交额萎缩使 `1.0% / 0.25%` 容量压力降至 `-2.43% / -4.66%`。

## 四、Codex 独立审计核验通过项与缺陷登记

- **通过项**：9/9 指定命令退出码 0；8/8 冻结文件与 `tests/test_cp4a.py` 及 8/8 `SHA256SUMS.txt` 零漂移；DigiCert TSA 离线 DER/CMS/根链验签通过；纯 stdlib 复算 14/14 指标 6 位小数完全一致；前 3 日冷启动收益严格为 `0.0`；3/3 门禁边界反例通过；补充延迟/容量/异常/四基准/Markdown 复算通过；`mf02-research v3.seal verify` 192 项通过。
- **永久登记的工程缺陷（严禁修改已冻结对象或借此重跑 `C05`）**：
  1. `P1-01`（预开封冻结脚本 `spot17/run_cp4a.py`）：外层试错账本 `registry/spot17/outer_trials.jsonl` 是在完成外层读取与回测后写入，而非在首次读取 `.m1` 分片前原子持久化登记；未发现任何重复执行迹象，但未来若新立项授权新实验，必须在首次读取封存区之前完成原子扣减与崩溃故障回执。
  2. `verify_cp4a.py`（预开封冻结脚本）：误调用内层 `C-P0` 围栏导致按字面子串 `'outer'` 拦截正常外层路径，已保留原件零改动并新增只读 `spot17/audit_cp4a.py`。
  3. `P2-01/02/03`（新增只读核验器 `spot17/audit_cp4a.py`）：已在不触碰任何冻结/TSA 锚定原件的前提下完成本地加固并补齐 `tests/test_audit_cp4a.py`（累计 40 项 pytest 通过）：补足文件系统变更事件拦截、真实路径白名单与严格 SQLite `file://` `mode=ro&immutable=1` URI 校验（明确 OS 只读沙箱为主边界）；实现离线 ASN.1 DER、CMS `messageDigest`、RSA PKCS#1 v1.5 签名、`id-kp-timeStamping` EKU 与 `DigiCert Trusted Root G4` 证书链自动验签；补齐延迟 0/1/5/60m（1x/2x）、容量 1%/0.25%、事前异常、全部四项基准、独立面板停牌推导、账本全字段交叉核对与 397 天六列 CSV 连续性/有限性校验（注：此加固版为收官工程补充，未另行追加第二轮 Codex 审计，不改变本次 `ARCHIVE_C_OUTER_FAIL` 结论）。
