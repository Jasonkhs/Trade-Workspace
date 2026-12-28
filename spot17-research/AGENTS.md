# spot17-research 工作边界（路线 C · 17 币无杠杆现货离线研究）

## 当前阶段：`ARCHIVE_C_OUTER_FAIL`（路线 C 已正式收口归档：`M_C = 5/5`，`M_C_outer = 1/1` 已耗尽）
- **声明**：历史仿真，非当年实录，不构成实盘可交易证明（`SIMULATION_ONLY`，`strict_access = 0`）。
- **最终研究裁决**：
  - `C05` 在 397 天一次性外层样本（`2025-11-21` 至 `2026-12-23`）录得 `1x/2x/3x` 净年化 `+3.42% / +2.95% / +2.48%`、`1x/2x` 小时最大回撤 `6.30% / 6.38%`、`Drop-Top-1 (OKB)` `-3.50% / -3.91%`。虽显著跑赢同期熊市基准（BTC `-41.91%`、17 币等权 `-46.42%`），但未通过 5 项事前硬门禁（未跑赢 `4%` 无风险现金底线且高度依赖单一币种），按 `F02-C` 契约正式裁定为 **`ARCHIVE_C_OUTER_FAIL`（`C05` 淘汰）**。
  - 外层一次性预算 `M_C_outer = 1 / 1` 已永久耗尽，**严禁依据外层结果对 `C05` 或路线 C 二次调参、新增候选或重跑外层**；不具备进入 Track B（前向纸面实录）或实盘资格。
  - Codex（`gpt-6.3-astra / ultra`，Windows MXC）9/9 命令、8/8 冻结指纹、DigiCert RFC 3161 TSA 离线签验、14/14 stdlib 指标与 3/3 反例均已独立确认，同时登记 1 项流程控制缺陷（`P1-01`：`run_cp4a.py` 账本写入晚于首次读盘）与 3 项新增核验器增强项（`P2-01/02/03`），详见 `docs/C-P4A_外层失败归档与Codex独立审计结论.md`。
- **物理隔离与不可篡改红线**：
  - 保留 `C-P0` 至 `C-P4A` 全部冻结文件、`protocol/F02-C.json`、`evidence/c_p4a/*` 与 `registry/spot17/outer_trials.jsonl` 零改动。
  - `mf02-research/`（`ARCHIVE_I05`、`M = 71`）、`okx_V5.0/`、`okx-v5-multifactor/` 及 `buffer`、`forward`、`custody`、其余 54 标的维持封存未触碰。
  - 严禁连接 OKX 账户、API 密钥或实盘下单接口。
