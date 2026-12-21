# 报告与入口层交接说明（阶段 2，GLM 负责范围）

涵盖 `reports/`、`main.py`、`README.md`、`configs/`（本文件不改
architecture.md 契约与 index.md 索引既有约束）。

## main.py 流水线

`main.py --config configs/default.yaml`（冒烟 `configs/smoke.yaml`，
不替代验收）依次执行：

1. **数据**：`generate_synthetic` / `load_bundle_from_csv`（`data.source`），
   `PITDataLoader`；决策标签日取 prices 唯一 date。
2. **因子**：`factors.compute_factors`（8 因子，注册表方向供 preprocess 消费）。
3. **预处理**：`preprocess.preprocess_factors` → 标准化 z + 原始覆盖表。
4. **标签**：`evaluation.make_labels(bundle, 7, 1)`（显式成熟时间）。
5. **单因子评估**：`evaluate_factor_panel`（RankIC/HAC/分层/衰减/换手/
   稳定性 + BH-FDR）、`factor_correlation`、逐因子 `incremental_ic`。
6. **四模型滚动合成**：调仓日（`backtest.rebalance_days`）逐日
   `combine.combine_with_diagnostics`（equal/icir/fama_macbeth/lightgbm），
   score 只在需要日期计算并缓存为宽表；诊断逐日记录（ML 训练/验证 IC/
   TreeSHAP/降级原因）。
7. **分段**：`segments.train_frac/validation_frac`（默认 0.6/0.2/其余 OOS）；
   分段指标表 `data/segment_metrics.csv` 明确区分 train/validation/oos/
   full_sample(非OOS)，**严禁把全样本当 OOS 表述**。
8. **回测**：`backtest.run_backtest` per 模型（optimized）+ baseline
   （`long_short` 前后分位等权，SUPPORTED_METHODS =
   optimized/long_short/long_hedged/long_only）；模型比较表并入回测
   **真实交易指标**（total_return/sharpe/max_drawdown/turnover_annualized/
   avg_gross_leverage/beta_to_market），非排名相关性替代。
9. **场景**（全部真实重跑）：`backtest.run_sensitivity`（成本×2/延迟+1/
   币池缩小）、`run_capacity_analysis`（nav_grid 来自
   `reports.scenarios.capital_navs`）、`run_stress_scenarios`（原生
   -20%/-35% 类比冲击）+ 命名类比冲击（`reports.scenarios.stress_windows`
   定义 2020-03/2021-05/2022-05/2022-11 **类比**情景：复制 bundle 施加
   窗口冲击后整链重跑，报告显式标注“非历史回放”）；币池变化
   （`universe_top_n_alt`）完整重跑因子链（`sensitivity_method` 限 equal）。
10. **报告**：`reports.write_report`。

## write_report 产物

- `report.md` / `report.html`（自包含，图片 base64；结论边界/模块说明/
  分段标注/ML 诊断/场景表）。
- `data/`：factor_summary、fdr、correlation、incremental_ic、
  ic_series__{factor|model}、scores__{model}、model_comparison、
  segment_metrics、scenarios、coverage、factor_metadata、
  **backtest__{run}__{ledger|positions|trades|attribution}.csv**（核账用
  独立 CSV，非仅 JSON 序列化）、backtest_summary.json、
  model_diagnostics.json、resolved_config.json、meta.json
  （seed/依赖版本/运行时长）、pipeline_errors.json。
- `figures/`：ic_series、quantile_nav、ic_decay、correlation、
  model_comparison、shap（TreeSHAP）、backtest_nav、scenarios。

## 配置键（configs/default.yaml，实际 schema）

- `labels.{horizon_days, execution_delay_days}`
- `preprocess.{winsorize.*, missing.fill, neutralization.*, standardize.*,
  directions, universe.min_cross_section}`
- `evaluation.{ic, hac, quantiles, decay, turnover, stability, fdr,
  annualization, label}`
- `combine.{embargo_days, equal, icir, fama_macbeth, lightgbm.*}`
- `backtest.{rebalance_days, portfolio_methods, fee_bps, slippage_bps,
  impact_exponent=0.5, funding_events_per_day, initial_nav, ...}`
  （执行层其余键见 backtest/helpers.py DEFAULTS；`impact_exponent=0.5`
  为参与率 sqrt 冲击口径，总成本幂 1.5，与研究设定一致）
- `reports.scenarios.{capital_navs, cost_multiplier, extra_execution_delay_days,
  universe_top_n_alt, sensitivity_method, stress_windows[]}`
- `segments.{train_frac, validation_frac}`
- data/universe/factors 段语义归 data-handoff.md，未改动。

## 纪律与已知边界

- `pipeline_errors.json` 验收要求为空 `[]`；任何阶段失败都会记录并继续，
  报告第六节如实展示。
- ML 诊断聚合（`data/model_diagnostics.json` 的 lightgbm 键）：
  n_calls/n_trained/n_degraded/degrade_reasons/mean_val_daily_ic/shap_mean，
  main 报告仅在 `ml_trained` 调仓日聚合，降级日不伪造。
- 命名压力冲击在 main.py `_named_stress_run`：复制 bundle、对窗口内
  OHLC 施加日均 shock × 波动放大、PITDataLoader 重建后整链真实重跑；
  声明为类比情景。
- evaluation 的标签/市场指数缓存键含 bundle 内容指纹：未来数据扰动
  测试会改变指纹触发真实重算，不会用缓存命中掩盖泄漏。
- smoke.yaml 缩小样本与 ML 门槛，仅验证链路；默认验收以 default.yaml
  为准（420 天 × 110 币）。
