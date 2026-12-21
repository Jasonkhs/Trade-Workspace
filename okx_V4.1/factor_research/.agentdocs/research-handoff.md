# 研究模块交接说明（preprocess / evaluation / combine）

阶段1 GLM 实现交接。接口签名严格遵守 architecture.md；本文档补充公开辅助函数、
配置键与诊断接口，供独立测试者与后续 main/reports 集成使用。

## 模块入口与公开函数

### preprocess/
- `preprocess_factors(factors, loader, config) -> (z_dict, coverage_dict)`
  返回标准化宽表与「填零之前」的原始可用性布尔表；逐日 PIT 币池截面处理。
- 公开辅助：`winsorize_cross_section(s, cfg)`、
  `neutralize_cross_section(y, log_mcap, sectors, cfg) -> (resid, diag)`、
  `zscore_cross_section(s, cfg)`、`default_config()`。
- 诊断：模块级属性 `preprocess_factors.last_diagnostics`（逐日币池数、
  中性化降级/豁免记录）。
- **币池来源**：逐日调用 `data.get_universe(loader, date, config)`（PIT，
  排除稳定币/包装币/上市<90天），不再直接使用 market 表全部 symbol；
  market 表仅用于市值/板块协变量。
- 市值因子豁免：`neutralization.exempt_factors`（默认
  `['log_mcap', 'size_log_mcap']`，覆盖契约占位名与 DeepSeek 实际因子名
  momentum_30d / reversal_3d / size_log_mcap / max_30d / amihud_illiq_30d /
  funding_rate_7d / oi_mcap_change_7d / unlock_30d_ratio），市值因子保留
  原值仅作风格暴露/风险因子，不做自中性化。
- **方向消费**：`preprocess_factors` 优先读取 factors 注册表
  （FACTOR_REGISTRY/REGISTRY/get_registry 等形态，取 `direction` 元数据）
  作为默认方向，`preprocess.directions`（yaml）可显式覆盖；注册表不可
  用时全部默认 +1 并继续。方向仅在 preprocess 翻转一次。
- **市值/板块 PIT**：`_daily_market` 在 as_of 快照内对每个 symbol 取
  「最近已发布」market 记录（available_at <= as_of 且 date <= as_of 的
  最大 date 行），兼容 `mcap_publication_lag_hours` 类延迟发布，不回填
  未来修订；combine 的 `_daily_mcap`、evaluation 市值稳定性同规则。

### evaluation/
- `make_labels(bundle, horizon=7, execution_delay=1)`：
  MultiIndex(date, symbol) 标签，列 return / excess_return / rank /
  entry_time / label_end / available_at。return = open[T+delay] →
  open[T+delay+horizon]；缺未来 open 时仅当「真实退市且退市事件日期
  <= 计划退出日」才用退市前最后收盘价提前结算，其余（含样本末尾 x 超界、
  未退市停牌）一律 NaN，禁止提前成熟。available_at 取退出 bar
  发布时间（缺省回退 label_end）。**显式成熟时间**：训练侧
  （combine）强制 `available_at <= date` 且 `label_end + embargo <= date`。
- `evaluate_factor(factor, labels, loader, config) -> dict`：
  summary / ic_series / quantile_returns / decay / turnover / stability /
  diagnostics。RankIC + Newey-West HAC t（maxlags 默认 horizon-1）；
  3/5 分层不重叠净值与多空指标（年化收益/夏普/最大回撤/胜率/多头端空头端）；
  IC 衰减（1/3/7/14 horizon，多 horizon 标签重建，loader.bundle 不可用时
  降级并写诊断）；换手（lag=1/5 排名自相关）；行情稳定性
  （BTCUSDT→BTC→ETH→等权指数回退，90 日窗口 ±20% 分牛/熊/震荡）与
  市值三分位稳定性。
- `factor_correlation(factors)`：逐日截面 Spearman 均值矩阵。
- `incremental_ic(factor, labels, controls, loader, config)`：
  对控制因子逐日截面正交化后的增量 RankIC（含 HAC t）。
- `evaluate_factor_panel(factors, labels, loader, config)`：批量评估 +
  Benjamini-Hochberg FDR（`fdr` 表列：t_hac / p_hac / p_fdr / pass_t3 /
  pass_fdr）。`fdr_adjust(pvals)` 亦可单独使用。
- 公开统计工具：`hac_tstat(series, maxlags) -> (t, p)`。

### combine/
- `combine(factor_z_dict, date, method, *, labels, loader, config) -> Series`。
- **`combine_with_diagnostics(...) -> (score, diag)`**：main/reports 请用此
  入口读取诊断（`combine` 仅返回分数）。
- `purged_matured_labels(labels, date, embargo_days, horizon)`：公开时间
  纪律工具（成熟 + purge/embargo 过滤），测试者可复用。
- 方法：
  - `equal`：截面均值（`equal.min_factors_per_symbol` 控覆盖）。
  - `icir`：滚动 90 期「已成熟」IC 的 ICIR 加权（负值截 0；成熟样本
    < `min_obs` 降级 equal 并标注）。
  - `fama_macbeth`：滚动 250 期逐日 WLS(√市值)+Ridge 截面回归，
    因子收益 EWMA(半衰期30) 外推为 β，score = Σβ_k·z_k。
  - `lightgbm`：滚动 `train_window`(500) 个成熟标签日训练；时间序末端
    `val_frac`(0.2) 验证，训练/验证重叠标签 purge + embargo；种子固定。
- **ML 降级纪律**：成熟行数 < `min_train_rows`(1000) 或日期数 <
  `min_train_dates`(120) 时降级 equal，诊断
  `{'degraded': True, 'reason': 'insufficient_history', 'fallback': 'equal',
  'lightgbm': {'ml_trained': False, ...}}`；lightgbm 未安装同理
  （`reason='lightgbm_not_installed'`）。绝不伪造训练/验证结果、绝不用
  未来标签。
- **ML 验证与 TreeSHAP**：真实训练后 `diag['lightgbm']` 含
  `ml_trained=True, val_rmse, val_rank_ic, val_daily_ic_mean,
  val_daily_ic_n, feature_importance_gain`；`diag['lightgbm_shap']` 含
  `mean_abs_contribution`（原生 `pred_contrib`，即 TreeSHAP，不依赖 shap
  包）；`diag['lightgbm_contributions_sample']` 为前 20 行逐币贡献 DataFrame
  （机器可读，main 报告可直接读取）。

## 配置键（统一嵌套 dict；yaml 集成时键名照抄）

`config['preprocess']`：`winsorize.{method,lower,upper,mad_k}`、
`missing.fill`、`neutralization.{enabled,min_symbols_for_sector,
exempt_factors,ridge_floor}`、`standardize.{method}`、
`directions{}`（方向仅在 preprocess 统一一次）、
`universe.min_cross_section`。

`config['evaluation']`：`ic.min_cross_section`、`hac.maxlags(null=horizon-1)`、
`quantiles.{n_list,rebalance}`（**兼容 yaml 直接给 list**：`quantiles: [3, 5]`
会被归一化为 `{'n_list': [3,5], 'rebalance': 'horizon'}`，DeepSeek yaml 的
list 形态无需改动）、`decay.horizons`、`turnover.lags`、
`stability.{trend_window,bull_threshold,bear_threshold,mcap_terciles,
benchmark}`、`fdr.alpha`、`annualization.days`、
`label.{default_horizon,default_execution_delay}`。

`config['combine']`：`embargo_days`、`equal.min_factors_per_symbol`、
`icir.{window,min_obs,clip_negative}`、
`fama_macbeth.{train_window,min_obs,ridge_alpha,ewma_halflife}`、
`lightgbm.{train_window,min_train_dates,min_train_rows,val_frac,
purge_overlap,label,params{},seed}`。默认值见各模块 `default_config()`。

## 对协作方（data/factors）的依赖与约定

- `loader.get_table(name, as_of_date)` 返回 PIT 过滤后的长表；
  `loader.bundle`（或 `_bundle`）保存原 DataBundle 供 IC 衰减重建标签。
- factors 宽表 index=date(UTC), columns=symbol；协方动量约定
  `close[t-3]/close[t-30]-1` 已知悉，评估/合成不依赖具体因子定义。
- 因子名若与默认豁免列表 `['log_mcap']` 不同（如 `size`），请在
  `configs/default.yaml` 的 `preprocess.neutralization.exempt_factors`
  中登记，避免市值因子被自中性化消灭。
- directions：方向元数据请并入 `preprocess.directions`（yaml），
  preprocess 之外的任何模块不再翻转方向。

## 已知边界 / 后续集成注意

- ML 验证与 TreeSHAP 数值仅在 `ml_trained=True` 时有意义；main 报告须
  先检查 `degraded` 标记。
- `evaluate_factor` 的 quantile 净值索引为 label_end（不重叠调仓）。
- 合成数据结果不得用于宣称盈利/有效；summary 内置 FDR/t>3 门槛提示。
- 阶段2 由 GLM 接 reports/main 时，请统一调用
  `combine_with_diagnostics` 与 `evaluate_factor_panel` 获取机器可读产物。


## 2026-11-27 验收更新：Purged K-Fold

LightGBM验证已由末端留出替换为日期分组的Purged K-Fold，默认`combine.lightgbm.cv_folds=3`（必须≥2）；`val_frac/purge_overlap`配置已移除。先按当前决策日过滤成熟标签，再在其历史窗口分折；同日横截面全部落在同一验证折。训练剔除验证持有区间重叠，验证后`embargo_days`隔离期实际生效。外层滚动预测最终重新拟合所有合格成熟历史，不用CV改变目标或调参。

原`val_rmse/val_rank_ic/val_daily_ic_mean`诊断键保留，语义现在为折外预测汇总；新增`validation_strategy/cv_folds/cv_folds_completed/cv_fold_metrics`。主程序`_ml_diag_summary`将每决策日期及折记录透传到报告`data/model_diagnostics.json`的`cv_history`，含每折样本数、时间范围、训练标签成熟上界及IC。历史折外IC不是交易OOS收益。

验收：原45测试保留，新增8项，最终53 passed（13.50秒）；全库lint/47文件format通过。
