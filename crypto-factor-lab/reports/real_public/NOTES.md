# 真实公开数据基线 — 运行说明与结果（2026-11-27）

> **状态：`invalidated_pending_funding_fix`。**
> 本目录的数字（含 2025 OOS 的 -20%）**不得作为结论**：非 8h 资金费结算事件被整体剔除，
> 账本中相关时段缺失资金费现金流（不是 0 费率）。修复并合并审查问题后会重跑；
> 那次重跑属于**纠错验证**，不是“全新未见样本外”。旧配置 hash 与新版本号均保留。

## 1. 这份结果是什么

- 数据：Binance 公开归档（`data.binance.vision`）的 **USDT 线性永续自身日线 OHLCV + 该合约真实 funding**，
  每个 ZIP 配对 `.CHECKSUM` 并校验 sha256（缺失/不一致即失败）。
- 样本：2023-01-02 ~ 2025-12-31 标签（1095 天），30 个合约；暖启动 2022-09~12 只用于因子/ADV/上市年龄。
- 标的池：**2023-01-01 时点冻结的流动性 cohort**（2022-09~12 四个月归档齐全 + 2022-12 成交额 top30），
  之后离场者保留但不补新人；不是全市场动态 top100，也不是市值池。`LUNAUSDT`/`LUNA2USDT` 按已知身份复用静态排除。
- 停用：`size_log_mcap`、`oi_mcap_change_7d`、`unlock_30d_ratio`（无 PIT 市值/OI/解锁来源）；
  `market`/`unlocks` 为空表；无 size 中性化、无 sector 历史去均值，仅 zscore + 截距。
- 执行：`available_at = bar_end`；信号 `close[T]`，执行 `open[T+2]`（= T+1d 00:00）。
  **这是研究观测假设，不是实测交易所发布延迟**；自检 35,757 个组合的最小间隔 = 24.0 小时、严格晚于可得时刻。
- 配置：`config_frozen.json` sha256 `245c2748…c21b3d`（版本 v1，历史见 `data_store/real/frozen/config_history.json`）。

## 2. 结果（**已作废，仅供参考**）

| 期段 | 策略 equal（美元中性 optimized） | BTC 买入持有 |
|---|---|---|
| train 2023 | -10.3%（Sharpe -0.76） | +153.9% |
| validation 2024 | -14.1%（Sharpe -0.84） | +119.2% |
| OOS 2025 | -20.0%（Sharpe -1.57） | -6.4% |
| 全样本 | -40.1%（Sharpe -1.08） | +432.5% |

这些数字的问题不止 funding：零回收敏感性、OOS 日数口径也在复核。**在修复重跑前不引用为结论。**

## 3. 已知错误与待修项（按严重度）

1. **非 8h 资金费事件被删除（现金流错误）**：实际剔除 **2,877** 个事件，涉及 3 个合约：
   - `MASKUSDT`：1,997/5,028（2025-06-07 ~ 2025-12-31，区间 1h/4h）
   - `BNXUSDT`：779/2,998（2025-02-09 ~ 2025-06-19，4h）
   - `SOLUSDT`：101/3,729（2022-11-09 ~ 2022-11-18，2h/4h）
   正确做法：**保留全部真实结算事件并使用原始每事件费率做现金流**；funding 因子可另用归一化值，
   但不得缩放或删除现金流事件。本目录旧账本在这些时段缺现金流，且缺口金额估计当前不可用
   （持仓时区对齐问题，匹配数 0），**不能说成 0 费率或影响可忽略**。
2. **零回收敏感性不是真实场景**：`zero_recovery.json` 只是“持仓敞口 × 最后 close”的估算，
   且 `positions` CSV 实测存的是**权重**（`sum|pos|≈gross_leverage≈1.16`）而非 units，
   金额计算错误；不得当作最坏界限，也不得据此说“影响可忽略”。修复后必须作为真实场景重跑。
3. **2025 OOS 日数口径**：ledger 末端到 `2026-01-01`（对应 2025-12-31 的 bar），
   2025 切片实际 366 行；年化分母与“2025 全年”表述待复核。
4. 报告模块原先硬编码合成数据免责声明，已改为按 `data_source` 生成（本次即修复项之一）。

## 4. 复现（修复后）

```powershell
.venv\Scripts\python.exe tools\real_data.py --config configs\real_binance.yaml
.venv\Scripts\python.exe main.py --config configs\real_binance.yaml
.venv\Scripts\python.exe tools\rebuild_report.py --config configs\real_binance.yaml
```

- 归档缓存 `data_store/real/raw/…`；来源/时间/sha256 见 `data_store/real/provenance.jsonl`。
- 质量：`data_quality.csv/json`、`missing_months.json`、`funding_interval_gaps.csv`、`funding_gap.json`。
- 版本：`data_store/real/frozen/config_history.json` + `config_versions/`（旧 hash 永不覆盖）。

## 5. 待 GLM 审查合并后再动

- funding 事件保留（schema/helpers/backtest 调用点）；
- OOS 日数与年化口径；
- 零回收场景的真实重跑方式（权重→名义额换算、退市结算价假设）；
- 其余由审查清单合并，避免重复修复。
