# v3 纠错复核 — 结果与口径（2026-11-27）

> 状态：`fix_revalidation`。这是**已见 OOS 后的纠错复核**，只修资金费/退市断档/零成交执行，
> 未做参数优化、未翻转因子方向；不是“全新未见样本外”。
> 取代 v2：v2 存在 BNX 断档跨段持仓（21 天）并在无价格日计资金费（P1），已作废。

## 1. 关键结果

| 期段（bar 区间） | equal 策略 | 日收益数 | BTC buy&hold（同收益日、无成本） |
|---|---|---|---|
| 2023 | -12.16%（Sharpe -0.88，MDD -18.9%） | 364 | +154.7%（Sharpe 2.34） |
| 2024 | -15.54%（Sharpe -0.94，MDD -28.1%） | 366 | +121.1%（Sharpe 1.75） |
| **2025 OOS** | **-14.38%（Sharpe -1.32，MDD -17.3%）** | **365** | -6.35%（Sharpe 0.05） |
| 全样本 | -36.48%（Sharpe -1.00，MDD -42.7%） | 1094 | +432.5% |

## 2. 必要敏感性（2025 OOS，均 365 个日收益）

| 场景 | OOS 收益 | OOS Sharpe | 说明 |
|---|---|---|---|
| base | -14.38% | -1.32 | fee 5 + slip 5 bps |
| cost_x2 | -16.53% | -1.49 | 成本翻倍 |
| delay_plus_1 | -14.98% | -1.11 | 执行再延 1 天 |
| zero_recovery | -9.90% | -0.80 | 同一信号/成本，退市回收=0 |

**零回收差额 +4.48 个百分点是整体场景差异**（2025 年内 FTM/BNX/EOS 三笔空头结算在零回收下获利，
合计约 +$28k）；不是“只来自某一笔”，且 2024 年的结算会改变后续 NAV，不能把差额归因到单个合约。
8 笔结算全部记录在 `zero_recovery.json`。

## 3. P1 核查结论（用 v2 trades + 原始 quote_volume 实证）

- v2 中 **21 个持仓行**落在零成交/无价格 bar：全部是 `BNXUSDT` 2023-02-02~02-22 断档跨段，
  旧实现用“最终 meta 版本”的退市日导致断档前一段未结算，并以陈旧价计资金费。
- v2 的 7 笔“零成交成交记录”均为 `delist_settlement` 结算行（日期在末根 bar 次日、无价格行），
  不是市场成交；但暴露了结算价依赖最后 close 的假设。
- v3 修复后断言：**零成交非结算成交 = 0；零成交持仓行 = 0**；BNX 断档在 2023-02-02 结算，
  8 笔结算（BNX 两段各一笔）。

## 4. 修复内容

1. **PIT 逐日退市面板**：`backtest/helpers._panels` 用 `meta_panel` 取当日可见 `delisting_date`，
   断档段可结算，不再用最终版本一刀切。
2. **零成交禁止交易**：`engine` 在 `volume<=0 且 open 有限` 时把目标权重拉回当前权重
   （记录 `zero_volume_blocked`），不开新仓也不平仓；价格缺失仍走 `untraded`。
3. **无价格日不计资金费**：避免用陈旧价格虚增现金流（记录而不是假装支付）。
4. **归档异常**：零成交尾段已截断（BNX 289 / FTM 359 / WAVES 568 / OCEAN 554 / REN 393 / MATIC 7 天）；
   价格结束后仍输出的常数资金费占位已标记（MATIC 1445、EOS 669、FTM 488、BNX 554 条），
   事件保留但不产生持仓现金流；`funding_audit.json` 可按 symbol 复核。
5. **资金费**：108,069 条事件全部保留（8h 105,192 / 4h 1,779 / 2h 99 / 1h 999），
   现金流用原始费率；`rate_per_8h = 原率 × 8 / interval` 仅因子归一。

## 5. 产物与指纹

- `report.md/html`、`data/scenarios.csv`、`data/scenarios_oos.csv`、`segment_performance.csv`、
  `zero_recovery.json`、`funding_audit.json`、`run_fingerprint.json`、`run.out/run.err/run.pid`。
- 指纹（v3）：`combined_sha256 = 4ab9e809…`；config `33a5a6b7…`；code `4b473ecf…`；
  data `cd6296e1…`（2,461 个归档 zip，3.3MB）。
- 配置版本：v3 `fabafccd…`；v1/v2 hash 与版本保留在 `config_history.json`。

## 6. 复现

```powershell
.venv\Scripts\python.exe main.py --config configs\real_binance_v3.yaml
.venv\Scripts\python.exe tools\segment_performance.py --config configs\real_binance_v3.yaml
.venv\Scripts\python.exe tools\fingerprint.py --config configs\real_binance_v3.yaml
```
