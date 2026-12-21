> **已被 v3 取代（P1）**：v2 中 BNX 2023-02 断档跨段持仓 21 天且以陈旧价计资金费，v2 结果仅作历史记录，不得引用。v3 见 reports/real_public_v3。

# v2 纠错复核 — 结果与口径（2026-11-27）

> 本目录是 **v2 纠错复核**：已见过 2023-2025 OOS 后，只修资金费/退市/分段口径，
> **未做参数优化、未翻转因子方向**。不是“全新未见样本外”，旧 v1 结果已作废并归档于
> `reports/real_public_v1_invalidated`（状态 `invalidated_pending_funding_fix`）。

## 1. 关键结果（2023-01-02 ~ 2025-12-31，模型 equal，30 合约冻结 cohort）

| 期段（bar 区间） | 策略 equal | 日收益数 | BTC buy&hold（同收益日、无成本） |
|---|---|---|---|
| 2023（2023-01-02~2023-12-31） | -11.94%（Sharpe -0.86，MDD -18.9%） | 364 | +154.7%（Sharpe 2.34） |
| 2024（2024-01-01~2024-12-31） | -14.53%（Sharpe -0.84，MDD -27.6%） | 366 | +121.1%（Sharpe 1.75） |
| **2025 OOS（2025-01-01~2025-12-31）** | **-19.55%（Sharpe -1.71，MDD -25.6%）** | **365** | -6.35%（Sharpe 0.05） |
| 全样本 | -39.45%（Sharpe -1.07，MDD -47.9%） | 1094 | +432.5% |

- Sharpe = 日收益均值/标准差 × √365；`annualized_return` 另列；OOS 恰 365 个日收益（2025-01-02~2026-01-01）。
- 结论与 v1 同向：**该等权因子基线在样本内外均无盈利证据**；v2 修的是现金流与结算口径，不是收益结论。

## 2. 必要的 3 个敏感性 + zero 场景（2025 OOS，全部 365 个日收益）

| 场景 | 2025 OOS 收益 | OOS Sharpe | 说明 |
|---|---|---|---|
| base（fee 5 + slip 5 bps） | -19.55% | -1.71 | 基准 |
| cost_x2（fee/slip/impact ×2） | -21.37% | -1.84 | 成本翻倍，方向不变 |
| delay_plus_1（执行再延 1 天） | -19.30% | -1.55 | 延迟不改变结论 |
| zero_recovery（退市回收=0，真实重跑） | -20.01% | -1.77 | 与 base 同信号/成本 |

零回收结算（`zero_recovery.json`，2 笔）：
- `MATICUSDT` 2024-09-13：units **-94,273**（空头），last_close 0.3846 → 0，`settlement_pnl +36,257`（空头在零回收下获利）；
- `EOSUSDT` 2025-05-23：units **6,720**（多头），last_close 0.746 → 0，`settlement_pnl -5,013`。
- 2025 OOS 差额 **-0.45 个百分点**（base -19.55% → zero -20.01%），只来自 EOS；MATIC 结算发生在 2024。

## 3. 本轮修复的事实

1. **资金费**：保留全部真实结算事件 **108,069** 条（raw == ingested，零删除），
   区间分布 `{8h: 105,192; 4h: 1,779; 2h: 99; 1h: 999}`；现金流用原始每事件费率，
   `rate_per_8h = 原率 × 8 / interval` 仅供因子归一。缺失结算日 **0**。
2. **退市/断档**：结算只发生在末根 bar 次日缺价时；`MATIC`/`EOS` 按最后 close（base）或 0（zero）结算。
   `BNXUSDT` 2023-02-01→2023-02-23 断档且价格比 54（1:54 单位跳变），
   切 segment：旧段按最后 close 结算，新段当新上市（重新满足 90 天），**不把跳变当收益**。
3. **分段**：按 bar 所属收益区间切片并保留段前锚点，2025 = 365 个日收益、2024 = 366；
   `2025-01-01` 的收益（属于 2024-12-31 bar）不再被算进 2025。
4. **执行**：`execution_audit` 35,757 个组合，最小间隔 24.0h、`strictly_later=true`；
   delay<2 构建直接拒绝。报告只称“研究观测假设”，不宣称实测发布延迟。
5. **配置版本**：v2 `6bb9012a…`，v1 `245c2748…` 保留在 `config_history.json` 与 `config_versions/`。

## 4. 仍需注意

- 资金费率按 bar 内基准价（open）近似名义本金；日线只有 OHLC，无盘中路径。
- 冲击成本为平方根近似，未用真实盘口校准；`baseline_long_short` 为无约束对照（OOS -57.5%，换手 62x），
  成本不可成交，不能当容量结论。
- 断档结算“按最后 close”是显式假设，不是可验证的交易所结算价；zero 场景是其保守对照。
- 归档保留由交易所决定；符号目录、cohort、配置 hash 均已落盘可复现。

## 5. 复现

```powershell
.venv\Scripts\python.exe tools\real_data.py --config configs\real_binance_v2.yaml
.venv\Scripts\python.exe main.py --config configs\real_binance_v2.yaml
.venv\Scripts\python.exe tools\segment_performance.py --config configs\real_binance_v2.yaml
.venv\Scripts\python.exe tools\zero_recovery.py --config configs\real_binance_v2.yaml
```

产物：`report.md/html`、`data/scenarios.csv`、`data/scenarios_oos.csv`、`segment_performance.csv`、
`zero_recovery.json`、`funding_audit.json`、`data_quality.csv`、`run.out/run.err/run.pid`。
