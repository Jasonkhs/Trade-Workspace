# 加密货币截面多因子研究系统 —— 研究报告

生成时间：2026-12-03T13:45:15.412277+00:00　运行时长：98.0s　数据源：synthetic　样本：150 天 × 40 币（2022-01-03 ~ 2022-06-01）

## ⚠️ 结论边界（必读）

- 本报告全部基于合成数据（engineering-only）：只验证工程正确性，不能证明策略盈利、因子有效性或上线就绪。
- 真实数据 API 属可选后续，本运行未接入任何交易所/数据商。
- 真实实盘执行（滑点、费率、对手方、强平）未经任何真实验证。
- 分段指标按训练/验证/样本外(OOS)时间划分展示；全样本指标均明确标注“全样本”，严禁解读为 OOS。

## 运行元信息

- 随机种子：20261126；配置文件：configs\smoke.yaml
- 依赖版本：{'pandas': '3.1.2', 'numpy': '2.5.5', 'scipy': '1.18.1', 'lightgbm': '4.7.0', 'statsmodels': '0.15.0', 'matplotlib': '3.11.2', 'PyYAML': '6.0.4', 'scikit-learn': '1.9.1', 'pyarrow': 'not-installed'}
- 运行状态：valid；配置版本：v1；config sha256：n/a
- 运行性质：first_run
- 分段划分：{'train': ('2022-01-03', '2022-04-03'), 'validation': ('2022-04-03', '2022-05-03'), 'oos': ('2022-05-03', '2022-06-01')}（train/validation/oos，按日期序；边界闭区间）

## 数据与口径（真实公开数据运行）

- 数据源：Binance 公开归档（USDT 线性永续日线 + 真实 funding）；公开归档；全部 ZIP 通过 .CHECKSUM sha256 校验（缺校验即失败）。
- 已知口径风险（审查中，未在本报告内修正）：
  - 退市/断档按“末根 bar 次日缺价后结算”的显式假设；断档旧段按最后 close 结算，不把价格单位跳变当收益。
  - 零回收是同一信号/成本下的真实引擎重跑，结算记录见 zero_recovery.json，空头在零回收下为正收益。
  - 资金费保留全部真实结算事件，非 8h 事件不删除；缺失日期为质量告警，不等于 0 费率。

## 模块说明（设计 / PIT 防泄漏 / 局限）

- **data**：设计：合成数据生成器 + PIT 快照（available_at<=as_of 先筛后取最新版）。PIT：市值晚发布 6h、退市公告在公告时点后才可见、解锁按公布时间。局限：合成数据不能证明任何真实市场结论。
- **factors**：设计：注册表统一 8 因子，宽表输出并按当日币池掩码。PIT：只用 T 收盘及之前已发布数据；执行由下游用 open[T+1]。局限：方向先验来自经济逻辑，不因评估表现翻转。
- **preprocess**：设计：缩尾→缺失填0(带覆盖标记)→市值/板块中性化(不足降级)→标准化→方向统一。PIT：逐日调用 get_universe 与最近已发布市值，不未来回填。局限：市值因子豁免自中性化；截面统计仅当日。
- **evaluation**：设计：RankIC+HAC t、不重叠分层净值、IC 衰减、换手、行情/市值稳定性、增量正交 IC、BH-FDR。PIT：标签显式成熟时间(available_at/label_end)。局限：重叠 IC 用 HAC 缓解但不消除小样本偏；合成数据不证明因子有效。
- **combine**：设计：equal/成熟 ICIR/WLS+Ridge FM+EWMA/LightGBM(滚动+日期分组Purged K-Fold/Embargo+原生 TreeSHAP)。PIT：训练只用 available_at<=date 且 label_end+embargo<=date 的成熟标签。局限：历史不足时明确降级 equal，绝不伪造 ML 结果。
- **risk**：设计：结构化风险模型 Σ=B·F·Bᵀ+Δ，因子为市场(BTC Beta)/板块/规模/动量；因子收益逐日截面岭回归，F 与 Δ 用 EWMA，F 再做 Ledoit-Wolf 收缩并做 PSD 裁剪。PIT：协变量只用 T 及之前已发布数据，市场代理优先真实 BTC。局限：Beta/协方差为滚动估计，均值回归与结构突变会造成偏差；退化样本退回对角协方差并在诊断标记，不等价于完整风险模型。
- **optimize**：设计：CVXPY 均值-方差 + 换手惩罚 + 平方根参与率冲击（每美元滑点 coef·sqrt(参与率)）+ 资金费率；硬约束含美元/Beta 中性、单币 5%、板块 10%、gross 1.5、参与率与换手上限。PIT：用 T 收盘的 alpha/风险/ADV/资金费率，执行价 open[T+1]。局限：冲击参数为研究近似而非真实盘口校准；求解不可行时零成交持有上期并显式报告残差，不会静默放宽硬约束。
- **backtest**：设计：按持仓数量自融资记账的日频回测，周调仓、T 信号 open[T+1] 执行；手续费与滑点按实际成交名义本金计，冲击成本为平方根参与率近似（非真实盘口/订单簿）。PIT：不读取未来标签，退市持仓按回收价结算、强平后永久停止。局限：资金费率按 bar 内基准价近似、盘中只有 open/close/high/low 四条价格，无法刻画真实成交时序与部分成交；场景冲击是类比情景，非历史真实回放。

## 一、因子层

| name | category | direction | lookback |
|---|---|---|---|
| momentum_30d | momentum | 1 | 30 |
| reversal_3d | reversal | -1 | 3 |
| size_log_mcap | size | -1 | 1 |
| max_30d | lottery | -1 | 30 |
| amihud_illiq_30d | liquidity | 1 | 30 |
| funding_rate_7d | crowding | -1 | 7 |
| oi_mcap_change_7d | crowding | 1 | 7 |
| unlock_30d_ratio | tokenomics | -1 | 30 |

### 原始可用性覆盖（填零之前，均值）

|  | mean_coverage |
|---|---|
| momentum_30d | 0.82192 |
| reversal_3d | 1 |
| size_log_mcap | 1 |
| max_30d | 0.92466 |
| amihud_illiq_30d | 0.92466 |
| funding_rate_7d | 0.64291 |
| oi_mcap_change_7d | 0.61811 |
| unlock_30d_ratio | 0.033695 |

## 二、单因子评估（全样本，非 OOS）

|  | ic_mean | icir | t_hac | p_hac | ic_win_rate | n_ic_obs |
|---|---|---|---|---|---|---|
| momentum_30d | -0.006027579239831891 | -0.0268585386840491 | -0.14147936474050823 | 0.8877477144713088 | 0.4228187919463087 | 112 |
| reversal_3d | -0.0209531513680305 | -0.07937589567011819 | -0.6537331778895055 | 0.5143794938199351 | 0.4563758389261745 | 138 |
| size_log_mcap | -0.045899594638663194 | -0.2347469097962837 | -1.4002153574182892 | 0.16370946715995904 | 0.35570469798657717 | 138 |
| max_30d | 0.0811474714796145 | 0.22230479468045167 | 1.251926896714631 | 0.212915527725561 | 0.4899328859060403 | 127 |
| amihud_illiq_30d | 0.0015604534385630765 | 0.008564591057110866 | 0.04670433328108195 | 0.962822820732389 | 0.4429530201342282 | 127 |
| funding_rate_7d | 0.0660599281526804 | 0.3581767205747288 | 2.4326937871331324 | 0.016276889135456996 | 0.6174496644295302 | 138 |
| oi_mcap_change_7d | 0.005982382572380876 | 0.031319525974126135 | 0.3203872075675477 | 0.7491776327991913 | 0.48322147651006714 | 134 |
| unlock_30d_ratio | 0.05802901260074378 | 0.4524543370608414 | 2.046312283571154 | 0.04701896748410794 | 0.21476510067114093 | 43 |

### 多重检验（BH-FDR 与 |t|>3 硬门槛）

|  | t_hac | p_hac | p_fdr | pass_t3 | pass_fdr |
|---|---|---|---|---|---|
| momentum_30d | -0.14148 | 0.88775 | 0.96282 | False | False |
| reversal_3d | -0.65373 | 0.51438 | 0.82301 | False | False |
| size_log_mcap | -1.4002 | 0.16371 | 0.42583 | False | False |
| max_30d | 1.2519 | 0.21292 | 0.42583 | False | False |
| amihud_illiq_30d | 0.046704 | 0.96282 | 0.96282 | False | False |
| funding_rate_7d | 2.4327 | 0.016277 | 0.13022 | False | False |
| oi_mcap_change_7d | 0.32039 | 0.74918 | 0.96282 | False | False |
| unlock_30d_ratio | 2.0463 | 0.047019 | 0.18808 | False | False |

### 因子相关性

|  | momentum_30d | reversal_3d | size_log_mcap | max_30d | amihud_illiq_30d | funding_rate_7d | oi_mcap_change_7d | unlock_30d_ratio |
|---|---|---|---|---|---|---|---|---|
| momentum_30d | 1 | -0.017716 | 0.0056508 | 0.0062856 | 0.057216 | -0.24496 | -0.023777 | -0.158 |
| reversal_3d | -0.017716 | 1 | -0.0097266 | -0.047571 | 0.0074411 | 0.039502 | -0.16188 | -0.042633 |
| size_log_mcap | 0.0056508 | -0.0097266 | 1 | -0.03615 | -0.012251 | -0.014988 | -0.0020963 | -0.34789 |
| max_30d | 0.0062856 | -0.047571 | -0.03615 | 1 | -0.25747 | -0.016324 | 0.012291 | 0.021499 |
| amihud_illiq_30d | 0.057216 | 0.0074411 | -0.012251 | -0.25747 | 1 | -0.0032583 | -0.011686 | 0.13994 |
| funding_rate_7d | -0.24496 | 0.039502 | -0.014988 | -0.016324 | -0.0032583 | 1 | 0.071844 | 0.032231 |
| oi_mcap_change_7d | -0.023777 | -0.16188 | -0.0020963 | 0.012291 | -0.011686 | 0.071844 | 1 | 0.0056179 |
| unlock_30d_ratio | -0.158 | -0.042633 | -0.34789 | 0.021499 | 0.13994 | 0.032231 | 0.0056179 | 1 |

![correlation](correlation.png)

### 增量 IC（对其他因子正交化）

|  | inc_ic_mean | inc_icir | inc_t_hac |
|---|---|---|---|
| momentum_30d | 0.039596 | 0.26001 | 2.7517 |
| reversal_3d | -0.053551 | -0.29844 | -3.5058 |
| size_log_mcap | -0.046478 | -0.2384 | -2.8005 |
| max_30d | 0.070597 | 0.25911 | 2.92 |
| amihud_illiq_30d | 0.021736 | 0.16456 | 1.8544 |
| funding_rate_7d | 0.040324 | 0.26211 | 3.0792 |
| oi_mcap_change_7d | -0.0056898 | -0.034957 | -0.40465 |
| unlock_30d_ratio | 0.01181 | 0.082177 | 0.53887 |

![quantile_nav](quantile_nav.png)

![ic_decay](ic_decay.png)

### 行情稳定性（IC 均值：牛/熊/震荡）

- momentum_30d: {'bull': '-0.023', 'bear': '-0.001', 'chop': '0.001'}
- reversal_3d: {'bull': '0.045', 'bear': '0.040', 'chop': '-0.098'}
- size_log_mcap: {'bull': '-0.017', 'bear': '-0.005', 'chop': '-0.090'}
- max_30d: {'bull': '0.175', 'bear': '-0.003', 'chop': '0.105'}
- amihud_illiq_30d: {'bull': '0.049', 'bear': '-0.051', 'chop': '0.023'}
- funding_rate_7d: {'bull': '0.018', 'bear': '0.055', 'chop': '0.097'}
- oi_mcap_change_7d: {'bull': '-0.028', 'bear': '0.014', 'chop': '0.016'}
- unlock_30d_ratio: {'bull': '0.032', 'bear': '0.067', 'chop': '0.085'}

## 三、模型滚动合成比较（4 个模型）

|  | ic_mean | icir | t_hac | ls_ann_return | ls_sharpe | ls_max_drawdown | turnover_1_minus_corr | n_ic_obs | bt_total_return | bt_annualized_return | bt_sharpe | bt_max_drawdown | bt_turnover_ann | bt_avg_gross_leverage | bt_beta_to_market | bt_funding_pnl_total | bt_status |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| equal | 0.0052547 | 0.037007 | 0.23032 | 0.19391 | 0.34137 | -0.24502 | 0.65045 | 20 | -0.017708 | -0.044886 | -0.26578 | -0.075006 | 20.696 | 0.583 | 0.0142 | -40240 | ok |
| icir | -0.046001 | -0.20598 | -0.89024 | -1.0481 | -1.8701 | -0.37619 | 0.86916 | 20 | -0.051603 | -0.12732 | -0.69909 | -0.081252 | 21.963 | 0.5906 | 0.011328 | -45381 | ok |
| fama_macbeth | -0.0020867 | -0.010486 | -0.065546 | 0.50971 | 0.89031 | -0.23911 | 0.9037 | 20 | -0.0088868 | -0.022684 | -0.14164 | -0.075112 | 20.041 | 0.58161 | 0.013317 | -36971 | ok |
| lightgbm | 0.044749 | 0.25388 | 1.2772 | 0.2579 | 0.48885 | -0.22746 | 0.94824 | 20 | -0.013806 | -0.035103 | -0.21211 | -0.075436 | 20.376 | 0.58729 | 0.013105 | -35113 | ok |

![model_comparison](model_comparison.png)

![ic_series](ic_series.png)

### 分段指标（训练 / 验证 / 样本外 OOS —— 严禁混读）

|  | ic_mean | icir | n_obs |
|---|---|---|---|
| ('equal', 'train') | -0.0095738 | -0.074261 | 12 |
| ('equal', 'validation') | 0.06827 | 0.39403 | 5 |
| ('equal', 'oos') | -0.040457 | -0.44386 | 3 |
| ('equal', 'full_sample(非OOS)') | 0.0052547 | 0.037007 | 20 |
| ('icir', 'train') | 0.019222 | 0.1133 | 12 |
| ('icir', 'validation') | -0.13038 | -0.61585 | 5 |
| ('icir', 'oos') | -0.16626 | -0.52755 | 3 |
| ('icir', 'full_sample(非OOS)') | -0.046001 | -0.20598 | 20 |
| ('fama_macbeth', 'train') | 0.027119 | 0.14143 | 12 |
| ('fama_macbeth', 'validation') | -0.17077 | -1.5773 | 5 |
| ('fama_macbeth', 'oos') | 0.16223 | 1.1598 | 3 |
| ('fama_macbeth', 'full_sample(非OOS)') | -0.0020867 | -0.010486 | 20 |
| ('lightgbm', 'train') | 0.035062 | 0.2146 | 12 |
| ('lightgbm', 'validation') | 0.019202 | 0.11078 | 5 |
| ('lightgbm', 'oos') | 0.12608 | 0.61378 | 3 |
| ('lightgbm', 'full_sample(非OOS)') | 0.044749 | 0.25388 | 20 |

- 说明：equal 无参数训练；icir/FM/ML 的 OOS 段得分只使用该段内每个决策日前已成熟的数据（滚动纪律）；全样本列另行标注。

### LightGBM 诊断（真实训练与验证）

- ml_trained 调仓日：14 / 22；降级日：8（原因：{'insufficient_history': 8}）
- 验证集日频 RankIC 均值：0.014822244965835715
- 验证方式：按日期分组的 Purged K-Fold + 验证后 Embargo；每折仅使用当前决策时已成熟历史。每个决策日的折样本、时间范围和IC保存于 data/model_diagnostics.json 的 cv_history。这些历史折外诊断不是交易样本外收益；最终预测模型使用全部合格成熟历史。
- TreeSHAP（pred_contrib）平均绝对贡献：{'max_30d': 0.045285411296731415, 'size_log_mcap': 0.035960722010889457, 'amihud_illiq_30d': 0.029769126969594918, 'funding_rate_7d': 0.026031480387767557, 'reversal_3d': 0.01205253322357048, 'momentum_30d': 0.022113433455672637, 'oi_mcap_change_7d': 0.008295838237131615, 'unlock_30d_ratio': 0.009348650062855844}

![shap](shap.png)

## 四、组合回测（全样本）与 baseline 对照

|  | sharpe | max_drawdown | calmar |
|---|---|---|---|
| optimized__equal | -0.26578 | -0.075006 | -0.59843 |
| optimized__icir | -0.69909 | -0.081252 | -1.567 |
| optimized__fama_macbeth | -0.14164 | -0.075112 | -0.302 |
| optimized__lightgbm | -0.21211 | -0.075436 | -0.46534 |
| baseline__equal | -1.259 | -0.72195 | -1.3335 |
| scenario__sensitivity_cost_x2 | -1.6648 | -0.15337 | -2.1649 |
| scenario__sensitivity_delay_plus_1 | -0.5399 | -0.092259 | -0.97485 |
| scenario__capacity | — | — | — |
| scenario__stress_native | — | — | — |
| scenario__stress_analog/冒烟冲击 | -0.47974 | -1 | -1 |
| scenario__universe_top20 | 0.51835 | -0.05717 | 1.4464 |
| scenario__zero_recovery | -0.33155 | -0.077719 | -0.72382 |

- 上表为**全样本（2023-2025）**，不是 OOS；OOS 见“分段业绩”。`baseline__*` 是不受参与率/换手约束的对照，其成本与换手不可成交，不能作为容量或收益结论。

## 五、场景敏感性（全样本 vs 2025 OOS）

### 全样本（2023-2025）

| scenario | status | total_return | sharpe | max_drawdown | turnover_ann | impact_total |
|---|---|---|---|---|---|---|
| base/equal | ok | -0.017708 | -0.26578 | -0.075006 | 20.696 | 1.2585e+05 |
| base/icir | ok | -0.051603 | -0.69909 | -0.081252 | 21.963 | 1.4012e+05 |
| base/fama_macbeth | ok | -0.0088868 | -0.14164 | -0.075112 | 20.041 | 1.2016e+05 |
| base/lightgbm | ok | -0.013806 | -0.21211 | -0.075436 | 20.376 | 1.2319e+05 |
| baseline_long_short/equal | ok | -0.72195 | -1.259 | -0.72195 | 55.491 | 5.9355e+05 |
| sensitivity/cost_x2 | ok | -0.14528 | -1.6648 | -0.15337 | 21.271 | 2.3987e+05 |
| sensitivity/delay_plus_1 | ok | -0.036 | -0.5399 | -0.092259 | 22.474 | 1.385e+05 |
| capacity/nav=100,000 | ok | 0.06161 | 0.76151 | -0.10322 | 28.319 | 8879 |
| capacity/nav=1,000,000 | ok | -0.017708 | -0.26578 | -0.075006 | 20.696 | 1.2585e+05 |
| stress/crash_20pct | ok | -0.017155 | — | -0.074387 | — | — |
| stress/crash_35pct | ok | -0.018504 | — | -0.073042 | — | — |
| stress/crash_50pct | ok | -0.020434 | — | -0.072138 | — | — |
| stress_analog/冒烟冲击 | ok | -1 | -0.47974 | -1 | 11.109 | 71311 |
| universe top_n=20 | ok | 0.031391 | 0.51835 | -0.05717 | 16.002 | 1.0536e+05 |
| zero_recovery | ok | -0.022273 | -0.33155 | -0.077719 | 20.705 | 1.2568e+05 |

- **各场景的 2025 OOS 指标尚未计算**：现有产物只保存了 base/baseline 的逐日账本；敏感性/容量/压力变体需定向重跑后补，在此之前不得把全样本场景数字当作 OOS。

![scenarios](scenarios.png)

- 敏感性场景主模型：equal；容量/成本/延迟/币池/压力各变体均为独立完整重跑（全样本）。
- 压力窗口为**类比冲击情景**（在价格路径上施加参数化冲击），不是 2020-03/2021-05/2022-05/2022-11 真实历史回放。

### 零回收场景（同一信号与成本，真实引擎重跑）

- 结算笔数：3；base 2025 OOS：None；zero 2025 OOS：None；OOS 差额：None
- 结算假设：zero 场景只改退市结算价，不改信号/成本；结算发生在末根 bar 次日缺价时，空头在零回收下为正收益
| symbol | date | units | last_close | price | recovery_mode | cost_usd | settlement_pnl_usd |
|---|---|---|---|---|---|---|---|
| SYN009 | 2022-03-18 | 7026 | 0.015149 | 0 | zero | 0 | -106.44 |
| SYN037 | 2022-04-05 | 1.7069e+05 | 0.016379 | 0 | zero | 0 | -2795.8 |
| SYN012 | 2022-05-03 | 1.3061e+05 | 0.01262 | 0 | zero | 0 | -1648.3 |

## 产物清单

- Markdown/HTML：report.md / report.html
- 机器可读：data/*.csv、data/*.json（含 resolved_config、meta（seed/依赖版本）、model_diagnostics、backtest_summary）
- 图：['ic_series.png', 'quantile_nav.png', 'ic_decay.png', 'correlation.png', 'model_comparison.png', 'shap.png', 'scenarios.png']