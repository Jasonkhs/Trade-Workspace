# 风险 / 优化 / 回测交接说明（阶段 2，DeepSeek 负责范围）

接口以 `.agentdocs/architecture.md` 为准；本文件只补充实现细节、配置键与已知限制。
不改动其他模块文件；`configs/default.yaml` 由 GLM 维护，以下键由本阶段模块读取并带代码内默认值，
GLM 可直接在 yaml 增加同名键覆盖。

## 1. 文件与公共接口

| 文件 | 内容 |
| --- | --- |
| `risk/__init__.py` | `estimate_risk`、`risk_contributions`、`factor_exposures`、`default_config` |
| `optimize/__init__.py` | `optimize_portfolio`、`default_config` |
| `backtest/__init__.py` | 只做导出：`run_backtest`、`run_capacity_analysis`、`run_sensitivity`、`run_stress_scenarios`、`default_config`、`DEFAULTS`、`SUPPORTED_METHODS` |
| `backtest/helpers.py` | 面板、资金费率矩阵、基线权重、约束违规、成交与成本记账 |
| `backtest/engine.py` | 主循环（执行/盯市/费率/退市/强平/决策） |
| `backtest/metrics.py` | 指标、归因、逐日对账 |
| `backtest/scenarios.py` | 容量 / 敏感性 / 类比冲击情景 |

公共签名与契约一致：

```python
estimate_risk(loader, date, symbols, config) -> dict
# covariance/exposures/factor_covariance/specific_variance/beta/diagnostics
# 额外返回 factor_returns（因子收益史）与 market_returns（市场代理收益）

optimize_portfolio(alpha, risk, previous_weights, adv, shortable, sectors,
                   funding, nav, config) -> dict        # weights/status/diagnostics

run_backtest(loader, scores, config, portfolio_method='optimized') -> dict
# ledger/positions/trades/metrics/attribution/diagnostics
# portfolio_method ∈ optimized / long_short / long_hedged / long_only
```

## 2. 风险模型

- 因子：`market`（对市场代理的滚动 Beta）、板块哑变量、`size`（log 流通市值截面 z）、
  `momentum`（30 日收益截面 z）。市场代理优先 `BTCUSDT/BTC/ETHUSDT/ETH`；合成数据自本版起
  固定含 `BTC`（其收益即共同市场因子），因此 `diagnostics.market_proxy="BTC"`，不再退化为等权代理。
- 因子收益：逐日截面岭回归 `r_t ≈ B_{t-1} f_t + ε_t`；`F` = 因子收益 EWMA 协方差 + Ledoit-Wolf 收缩；
  `Δ` = EWMA 残差方差向截面中位数收缩；`Σ = B F Bᵀ + Δ`，特征值裁剪保证 PSD。
- 数据不足（<30 日、无 Beta、无因子收益）时返回对角协方差并置 `diagnostics.degraded=True`，
  不影响下游继续运行。
- 配置键（`config['risk']`）：`lookback_days`(90)、`min_obs`(30)、`halflife_days`(45)、
  `beta_window`(60)、`market_symbols`、`ridge_alpha`(1e-6)、`shrinkage`(ledoit_wolf)、
  `specific_shrink`(0.5)、`variance_floor`(1e-8)、`psd_floor`(1e-10)、`sector_min_symbols`(5)、
  `momentum_window`(30)。

## 3. 组合优化

目标（最小化）：

```
-alpha·w + (λ/2) wᵀΣ_h w + κ Σ|Δw| + coef Σ |Δw|^{1+exp} (NAV/ADV)^{exp} + funding·w
```

- `Σ_h = Σ_daily × risk_horizon_days`；冲击成本按「每美元滑点 = coef·sqrt(参与率)」：
  总成本 `= coef·|trade_usd|·sqrt(参与率)`，权重口径 `coef·|Δw|^1.5·sqrt(NAV/ADV)`
  （`impact_exponent=0.5` 作用在参与率上，参与率 `= |Δw|·NAV/ADV`），与回测成交记账完全一致。
  配置键 `impact_exponent` 默认 **0.5**（此前误写 1.5 会得到 2.5 次幂，已纠正）。
- 硬约束：美元中性、Beta 中性（`neutrality=dollar_beta`）、`|w_i| ≤ max_weight`、
  板块净暴露 ≤ `max_sector_net`、gross ≤ `max_leverage`、
  `|Δw_i| ≤ participation_rate·ADV_i/NAV`、无永续 `w_i ≥ 0`、`Σ|Δw| ≤ max_turnover`。
- 上一期持仓中已退出币池的标的会并入求解变量（只允许减仓 `Δw ≤ 0`），不会凭空消失。
- 不可行处理**不删除任何硬约束**（含换手上限）：
  1) 完整目标求解；2) 同一组硬约束下 alpha 置零做纯降风险求解；
  3) 仍不可行则零成交、原样持有上期持仓（`execution_policy="hold_no_trade"`），
  逐项残差写入 `diagnostics.constraint_residuals` 并标 `feasible=False`、状态 `infeasible_hold_previous`；
  绝不缩放持仓（缩放会新增交易、可能违反参与率/可做空/中性），也不把放宽约束的结果称为 optimal。
- 退出币池的持仓：只允许从原方向向 0 收缩（多头 0≤w≤w_prev，空头 w_prev≤w≤0），
  不再固定 `Δw≤0`，因此空头也能买回；另有 `exit_close_penalty` 软惩罚促使残余仓位归零。
- `status ∈ optimal / feasible_derisk_only / infeasible_hold_previous / fallback_zero / empty`；
  `diagnostics` 同时给出 `feasible`、`execution_policy(full|derisk_only|hold_no_trade)`、
  `alpha_mode`、`constraint_residuals` 与逐步 `degradation_steps`。
- 配置键（`config['optimize']`）：`risk_aversion`(5)、`turnover_penalty`(0.001)、`max_weight`(0.05)、
  `max_sector_net`(0.10)、`max_leverage`(1.5)、`participation_rate`(0.10)、`max_turnover`(0.60)、
  `alpha_scale`(0.01)、`exit_close_penalty`(100.0)、`impact_coef`(1.0)、`impact_exponent`(0.5)、`funding_days`(7)、
  `funding_scale`(1.0)、`risk_horizon_days`(7)、`neutrality`(dollar_beta)、`solver`(CLARABEL)、
  `weight_epsilon`(1e-6)、`feasibility_tol`(1e-6)。
- 求解器顺序：配置 solver → CLARABEL → SCS → OSQP；求解器 warning 已静默，靠残差复核。

## 4. 回测记账口径

- 面板按 PIT 复刻：同一 `(date,symbol)` 的价格/成交额多版本按 `available_at` 到达顺序应用，
  每个视图日只看到当时已发布版本（T+8 才发布的 T 日修订不会回写历史成交，也不进入当时未发布的 ADV）；
  板块取该日已发布的最新 market 记录。资金费率按 `(date,symbol)` 事件唯一键去重，只结算一次，
  且只用 `available_at <= 标签` 的版本（因子侧的历史费率统计同规则）。
- 信号用 `close[T]`，执行用 `open[T+delay]`（默认 delay=1）；日频盯市、每
  `rebalance_days`(7) 个标签调仓一次，持仓数量在两次调仓之间不变（权重自然漂移）。
- 账本：`cash + Σ units·price`。逐日 `pnl_price` 独立按「旧持仓跳空 + 新持仓日内」计算，
  `pnl_settlement` 为事件残差（退市结算/强平/停牌盯市），非事件日应 ≈0；`diagnostics.reconciliation`
  给出 `max_abs_gap` 与事件日数量（自检 5e-10 量级）。
- 资金费率：每个 bar 内 00/08/16 UTC 事件费率求和，按 `units·bar 内基准价` 计，
  正费率多头支付、空头收取；`funding_pnl` 记入账本，事件数在 `diagnostics.funding_event_days`。
- 退市：标的从价格面板消失且 meta 退市日 <= 当日时，按最后可交易收盘价（回收价）结算，
  扣 `delist_liquidation_cost_bps`，每个标的只结算一次；回收价恰为 0 也会结算并移除持仓。
  持仓不会因离开币池而消失。
- 强平：用 `low`（多头）/`high`（空头）构造逆向极端价估计最差权益；低于
  `maintenance_margin_ratio × gross_notional` 或 ≤0 时按该极端价全部平仓，平仓费按
  **实际平仓名义额** `Σ|units·adverse_price| × liquidation_fee_bps` 计，`halted=True`
  且永久停止交易；权益 ≤0 同样永久停止。
- 基线：`long_short`（前后 20% 等权，各 `leg_gross`）、`long_hedged`（多头 + 按篮子 Beta 对冲）、
  `long_only`；每期按 optimize 的硬约束逐项计算真实违规写入 `diagnostics.violations`。
- 归因（`attribution`）：`market/size/sector/momentum/alpha/fees/slippage/impact/funding/delist/drift_residual/total`。
  因子部分用调仓日暴露与期间收益截面回归得到，`alpha = 期间毛收益 − 因子贡献`；
  `drift_residual` 吸收复利效应与调仓时点差异（算术归因 vs 几何净值），
  `total` 行等于全程几何收益，`diagnostics.attribution_reconciliation.gap` 应为 0。
- 优化器“不可行”不会静默：`diagnostics.infeasible_rebalances`、`execution_policy` 与
  每期 `constraint_residuals` 均进入回测诊断；目标违反硬约束会写入 `violations`。
- 指标（`metrics`）：total/annualized return、vol、Sharpe、Calmar、最大回撤、周胜率、
  年化换手、平均 gross、对市场 Beta/相关、费用/滑点/冲击/资金费率/退市成本总额、持仓数、是否强平。
- 配置键（`config['backtest']`）：`rebalance_days`(7)、`execution_delay`(1)、`fee_bps`(5)、
  `slippage_bps`(5)、`impact_coef`(1.0)、`impact_exponent`(0.5)、`initial_nav`(1e6)、
  `maintenance_margin_ratio`(0.10)、`liquidation_fee_bps`(50)、`delist_liquidation_cost_bps`(100)、
  `adv_window`(30)、`quantile`(0.20)、`leg_gross`(0.50)、`long_gross`(1.00)、`min_trade_usd`(1)、
  `annualization_days`(365)、`market_symbols`、`hedge_symbol`(None，指定单资产对冲腿)、`risk_free_rate`(0)。

## 5. 情景 helper

- `run_capacity_analysis(loader, scores, config, nav_grid=[1e5,1e6,1e7], method)`：返回
  `table`（nav、收益、Sharpe、回撤、冲击成本、年化换手），冲击成本随 NAV 上升。
- `run_sensitivity(...)`：`base / cost_x2 / delay_plus_1 / universe_60` 四组对比。
- `run_stress_scenarios(...)`：在样本 60% 处施加 -20%/-35% 单日冲击（类比情景，非历史回放），
  输出是否强平与权益路径；压力情景通过复制 bundle 后重建 loader 实现。

## 6. 自检证据（本轮实跑，非零成交）

- ` .venv\Scripts\python.exe -m pytest -q tests ` → 21 passed（0 warning）。
- `ruff check data factors risk optimize backtest` → All checks passed；`ruff format` 已统一。
- 非零成交与账本恒等式（full 默认数据，long_short）：2407 笔成交、58 个成交日，
  `reconciliation.max_abs_gap ≈ 5.6e-10`，`attribution_reconciliation.gap = 0.0`。
- 平方根冲击一致性：`coef·|Δw|^1.5·sqrt(NAV/ADV)·NAV` 与
  `coef·|trade_usd|·sqrt(参与率)` 数值相等（实跑 3535.53 == 3535.53）。
- 不可行显式化：把 `max_turnover` 压到 1e-9 后返回
  `status=infeasible_hold_previous`、`execution_policy=hold_no_trade`、`feasible=False`、
  `delta_sum=0` 且逐项残差可见，不再出现“放宽换手后称 optimal”。
- 对冲：构造含 `BTC` 的截面时 `hedge_mode=single_asset`、`BTC` 权重 -0.75、对冲后 beta=0.0；
  无 BTC 时 `hedge_mode=beta_weighted_basket`、对冲后估计 beta≈0。
- 退市结算：4 个退市标的各结算 1 次（无重复结算），结算价取最后可交易收盘价并计成本。
- 强平后永不复活：把 `maintenance_margin_ratio` 调到 5.0 强制触发，强平 1 次后
  `halted=True`，此后净值恒定、成交 0、持仓 0。
- PIT：仅篡改 `date > cut` 的未来价格后，`cut` 之前成交与账本逐字节相同、之后净值不同。
- 情景：`run_stress_scenarios` 对 -20%/-35%/-50% 产生不同收益与回撤（类比情景）；
  `run_capacity_analysis` / `run_sensitivity` 在 smoke 集成中已由 main 成功调用。
- 性能：`get_universe` 单期从 ~1.0s 优化到 ~0.18s（meta 面板向量化 + price_dates 缓存），
  110 个决策日的 preprocess 由 ~115s 降至数十秒。

## 7. 审计回归修复（本轮）

- 回测面板改为“按 `available_at` 逐版本应用”的 PIT 面板：修复“T+8 修订改写 T 日历史成交”。
- 优化器现在收到**全部实际旧仓**（含刚退出币池的标的），退出标的只允许向 0 收缩，
  空头可买回；另加 `exit_close_penalty` 促使其归零。
- 强平费改为按实际平仓名义额计（不再按剩余权益）。
- 退市回收价 == 0 也会结算并移除持仓；资金费率同一 `(date,symbol)` 事件只结算一次，
  因子侧历史费率统计同规则。

## 8. 数据变更提醒

- 自本版起 `generate_synthetic` 必含 BTC 基准（详见 `.agentdocs/data-handoff.md` 第 7 节）。
  加入 BTC 改变了随机数消费顺序，**旧合成数据/`data_store` 缓存不可复用**；GLM 的默认与 smoke
  重跑需先重新生成数据。schema、PIT 时序、`available_at` 规则未变，21 项既有测试仍全过。

## 8. 已知限制

- 冲击成本公式是研究近似（参与率 1.5 次幂），未校准真实盘口；合成数据上只验证工程正确性。
- `long_hedged` 用等权篮子 Beta 近似 BTC 对冲，残余 Beta 约 -0.2 量级（无 BTC 标的时无法精确对冲）。
- 归因在算术收益空间做分解，`drift_residual` 含复利与调仓时点差异；报告应把它单列。
- 资金费率按 bar 内基准价（open）计名义本金，未对每个事件单独取盘中价。
- 优化器单期约 1~2 秒（CLARABEL + 1.5 次幂锥），全样本 60 期约 2 分钟；容量/敏感性会多次重跑。
- 回测只使用传入的 `scores`，不读取 evaluation 标签；标签成熟/Purged 由 combine/evaluation 负责。
