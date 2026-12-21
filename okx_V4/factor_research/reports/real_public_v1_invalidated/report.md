# 加密货币截面多因子研究系统 —— 研究报告

生成时间：2026-11-27T09:14:54.321133+00:00　运行时长：2002.3s　数据源：binance　样本：1095 天 × 30 币（2023-01-02 ~ 2025-12-31）

## ⚠️ 结论边界（必读）

- 本报告基于 Binance 公开归档（USDT 线性永续日线 + 该合约真实 funding）的可核验基线：数据链路与口径可复现，但不证明策略盈利、因子有效性或上线就绪。
- 标的池为 liq_adv_2022-09_2022-12_top30 冻结 cohort（30 个合约，含其后离场者、不补新人），是初始时点流动性池，不是全市场动态 top100，也不是市值池。
- 无 PIT 市值/OI/解锁来源：size_log_mcap, oi_mcap_change_7d, unlock_30d_ratio 已停用；size 中性化、市值加权、sector 历史去均值均禁用，仅 zscore + 截距；market/unlocks 为空表，未用任何合成值填补。
- 执行时点为研究观测假设：信号 bar_end 之后使用下一根日线 open（配置 execution_delay_days），不是实测交易所发布延迟；实盘滑点/费率/对手方/强平未经真实验证。
- 全样本与样本外(OOS)指标必须分开读：分段结果按冻结日期切分，全样本数字不得表述为 OOS。

## ⛔ 结果状态：invalidated_pending_funding_fix

- 本运行的资金费率处理有已知错误：非 8h 结算事件被整体剔除，导致账本中相关时段的资金费现金流缺失（不是 0 费率）。
- 因此本报告的收益/Sharpe/回撤（含 2025 OOS 数字）**不得作为结论**，仅保留为待修复的中间结果。
- 零回收敏感性当前只是敞口估算，且 positions 列疑似为权重而非 units，金额不可用；修复后将作为真实场景重跑。
- 修复并合并审查问题后重跑的版本属于**纠错验证**，不是“全新未见样本外”；配置变更会保留旧 hash 与新版本号。

## 运行元信息

- 随机种子：20261126；配置文件：configs\real_binance.yaml
- 依赖版本：{'pandas': '3.1.1', 'numpy': '2.5.5', 'scipy': '1.18.1', 'lightgbm': '4.7.0', 'statsmodels': '0.15.0', 'matplotlib': '3.11.2', 'PyYAML': '6.0.4', 'scikit-learn': '1.9.1', 'pyarrow': 'not-installed'}
- 运行状态：invalidated_pending_funding_fix；配置版本：v1；config sha256：245c27487ce051078bb7a41b9198a289f6e852b5e00a90cabd717de849c21b3d
- 运行性质：first_run_2023_2025（已作废；修复后重跑属于纠错验证，不是全新未见 OOS）
- 分段划分：{'train': ['2023-01-02', '2023-12-31'], 'validation': ['2023-12-31', '2024-12-31'], 'oos': ['2024-12-31', '2025-12-31']}（train/validation/oos，按日期序；边界闭区间）

## 数据与口径（真实公开数据运行）

- 数据源：Binance 公开归档（USDT 线性永续日线 + 真实 funding）；2461 个已校验归档文件；全部 ZIP 通过 .CHECKSUM sha256 校验（缺校验即失败）。
- 标的池：liq_adv_2022-09_2022-12_top30；规则：uma archive full enumeration; standard USDT perp only; 4 monthly keys present; 2022-12 quote_volume top30; benchmark added outside the pool; no future-performance ranking；入选 30 个（含基准 BTCUSDT）。
- 池内合约：BTCUSDT, ETHUSDT, DOGEUSDT, BNBUSDT, XRPUSDT, LTCUSDT, SOLUSDT, AXSUSDT, MASKUSDT, MATICUSDT, APEUSDT, LINKUSDT, CHZUSDT, BNXUSDT, FTMUSDT, DYDXUSDT, ETCUSDT, ADAUSDT, WAVESUSDT, OCEANUSDT, EOSUSDT, DOTUSDT, OPUSDT, FILUSDT, RENUSDT, BANDUSDT, NEARUSDT, AVAXUSDT, RLCUSDT, GMTUSDT
- 身份复用静态排除（不按未来价格优选）：LUNA2USDT（LUNA2 为过渡 symbol，与 LUNAUSDT 存在同一资产双记录）；LUNAUSDT（旧 LUNA（后更名 LUNC）与 Terra 2.0 LUNA 共用 symbol，归档序列跨 rename）
- 覆盖：30 个合约、35819 根日线、105192 条 8h funding；坏 OHLC 0 条、缺口合约 1 个。
- 末端提前结束：EOSUSDT, MATICUSDT（疑为改名/迁移），按最后 close 结算；未纳入后继合约。
- 资金费率仅使用 funding_interval_hours==8 的结算；共剔除 2877 个非 8h 事件、涉及 3 个合约。**缺失事件不等于 0 费率**：这些时段的资金费现金流为缺口，未计入账本。
  - MASKUSDT：剔除 1997/5028 次（2025-06-07 ~ 2025-12-31，区间 [1.0, 4.0] 小时）
  - BNXUSDT：剔除 779/2998 次（2025-02-09 ~ 2025-06-19，区间 [4.0] 小时）
  - SOLUSDT：剔除 101/3729 次（2022-11-09 ~ 2022-11-18，区间 [2.0, 4.0] 小时）
  - 缺口对现金流的影响：现有估算未成功匹配持仓（时区对齐问题，匹配数=0），因此**不能**说影响为 0；缺口现金流未计入账本，待修复后重算。
- 已知口径风险（审查中，未在本报告内修正）：
  - zero_recovery.json 的金额用 positions CSV 列 × 最后 close 计算；该 CSV 实测存的是权重（sum|pos|≈gross_leverage≈1.16），不是 units，因此其“最坏损益/占 NAV 比例”不可用，**不得**当作最坏界限或“影响可忽略”。
  - 2025 OOS 切片含 2026-01-01 结算标签（对应 2025-12-31 那根 bar），n_days=366；年化分母口径待复核。
  - 非 8h funding 事件被剔除后，相关时段的资金费现金流为缺口；缺口金额估计当前不可用（见上），未计入账本。

### 分段业绩（冻结划分，策略 vs BTC）

|  | segment | series | total_return | annualized_return | vol | sharpe | max_drawdown | n_days |
|---|---|---|---|---|---|---|---|---|
| 0 | train_2023 | strategy_equal | -0.10255 | -0.10308 | 0.13573 | -0.75946 | -0.18948 | 364 |
| 1 | validation_2024 | strategy_equal | -0.14123 | -0.14123 | 0.1682 | -0.83965 | -0.27935 | 366 |
| 2 | oos_2025 | strategy_equal | -0.20012 | -0.20012 | 0.12739 | -1.5709 | -0.25541 | 366 |
| 3 | train_2023 | btc_buy_hold | 1.539 | 1.5521 | 0.44232 | 3.509 | -0.20009 | 364 |
| 4 | validation_2024 | btc_buy_hold | 1.1922 | 1.1922 | 0.53159 | 2.2426 | -0.26255 | 366 |
| 5 | oos_2025 | btc_buy_hold | -0.063504 | -0.063504 | 0.41674 | -0.15238 | -0.32046 | 366 |

## 模块说明（设计 / PIT 防泄漏 / 局限）

- **data**：设计：Binance 公开归档（USDT 线性永续日线 + 真实 funding），ZIP 强制 .CHECKSUM 校验；标签 date=bar_end，available_at=bar_end，执行按整根日线延迟。PIT：按 available_at 先筛后取最新；退市只在最后一根真实 bar 之后剔除。局限：无 PIT 市值/OI/解锁来源（market/unlocks 为空表），归档保留由交易所决定。
- **factors**：设计：注册表 8 因子中仅启用 5 个（动量/反转/MAX/Amihud/funding）；size/OI/解锁因子因无 PIT 数据源停用并记录。PIT：只用 T 收盘及之前已发布数据，方向先验固定、不按评估表现翻转。局限：因子覆盖依赖公开归档字段，资金费率的非 8h 结算口径待修复。
- **preprocess**：设计：缩尾→缺失填 0（保留覆盖标记）→标准化→方向统一；无市值/板块历史时禁用中性化，仅 zscore + 截距，并在逐日诊断记录降级原因。PIT：逐日调用 get_universe，不使用未来回填。局限：缺少 size/sector 中性化，组合会保留相应暴露。
- **evaluation**：设计：RankIC+HAC t、不重叠分层净值、IC 衰减、换手、行情/市值稳定性、增量正交 IC、BH-FDR。PIT：标签显式成熟时间(available_at/label_end)。局限：重叠 IC 用 HAC 缓解但不消除小样本偏；合成数据不证明因子有效。
- **combine**：设计：equal/成熟 ICIR/WLS+Ridge FM+EWMA/LightGBM(滚动+日期分组Purged K-Fold/Embargo+原生 TreeSHAP)。PIT：训练只用 available_at<=date 且 label_end+embargo<=date 的成熟标签。局限：历史不足时明确降级 equal，绝不伪造 ML 结果。
- **risk**：设计：结构化风险模型 Σ=B·F·Bᵀ+Δ，因子为市场(BTC Beta)/板块/规模/动量；因子收益逐日截面岭回归，F 与 Δ 用 EWMA，F 再做 Ledoit-Wolf 收缩并做 PSD 裁剪。PIT：协变量只用 T 及之前已发布数据，市场代理优先真实 BTC。局限：Beta/协方差为滚动估计，均值回归与结构突变会造成偏差；退化样本退回对角协方差并在诊断标记，不等价于完整风险模型。
- **optimize**：设计：CVXPY 均值-方差 + 换手惩罚 + 平方根参与率冲击 + 资金费率；硬约束为美元/Beta 中性、单币上限、gross、参与率与换手上限。PIT：用 T 收盘的 alpha/风险/ADV/资金费率，执行价在 T 之后的日线 open。局限：冲击参数为研究近似；求解不可行时零成交持有上期并显式报告残差。
- **backtest**：设计：按持仓自融资记账的日频回测，周调仓；执行时点为研究观测假设（信号 bar_end 之后第 1 根日线 open，即 open[T+2]），不是实测交易所发布延迟。PIT：不读取未来标签；末端缺数据按最后 close 结算，并单列敞口估算（非重跑敏感性）。局限：日线仅 OHLC，无法还原盘中路径；冲击成本为研究近似；资金费率只使用 8h 结算事件，非 8h 事件被剔除（缺口单列，不当作 0 费率）。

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

- **未启用**（无数据源，未参与计算与合成）：size_log_mcap, oi_mcap_change_7d, unlock_30d_ratio。

### 原始可用性覆盖（填零之前，均值）

|  | mean_coverage |
|---|---|
| momentum_30d | 0.99936 |
| reversal_3d | 1 |
| max_30d | 0.99967 |
| amihud_illiq_30d | 0.99662 |
| funding_rate_7d | 0.98873 |

## 二、单因子评估（全样本，非 OOS）

|  | ic_mean | icir | t_hac | p_hac | ic_win_rate | n_ic_obs |
|---|---|---|---|---|---|---|
| amihud_illiq_30d | -0.10945674722314241 | -0.33782361787673754 | -5.32267532555098 | 1.2418306627459685e-07 | 0.37294332723948814 | 1087 |
| funding_rate_7d | 0.018044146562537597 | 0.08437910380222954 | 1.3965749664405491 | 0.1628267694864869 | 0.5539305301645339 | 1087 |
| max_30d | 0.08559484916027868 | 0.3449275225409939 | 5.691751908599244 | 1.61684594601752e-08 | 0.623400365630713 | 1087 |
| momentum_30d | 0.01537647211266085 | 0.05713344031696297 | 0.952010730604021 | 0.3413033693616727 | 0.5146252285191956 | 1087 |
| reversal_3d | 0.013565505047055181 | 0.0496039367508854 | 1.1295530055716694 | 0.25891405083152974 | 0.5228519195612431 | 1087 |

### 多重检验（BH-FDR 与 |t|>3 硬门槛）

|  | t_hac | p_hac | p_fdr | pass_t3 | pass_fdr |
|---|---|---|---|---|---|
| momentum_30d | 0.95201 | 0.3413 | 0.3413 | False | False |
| reversal_3d | 1.1296 | 0.25891 | 0.32364 | False | False |
| max_30d | 5.6918 | 1.6168e-08 | 8.0842e-08 | True | True |
| amihud_illiq_30d | -5.3227 | 1.2418e-07 | 3.1046e-07 | True | True |
| funding_rate_7d | 1.3966 | 0.16283 | 0.27138 | False | False |

### 因子相关性

|  | momentum_30d | reversal_3d | max_30d | amihud_illiq_30d | funding_rate_7d |
|---|---|---|---|---|---|
| momentum_30d | 1 | 0.016146 | -0.28486 | -0.22041 | 0.0087859 |
| reversal_3d | 0.016146 | 1 | 0.016118 | 0.075818 | 0.0027446 |
| max_30d | -0.28486 | 0.016118 | 1 | -0.19339 | 0.022555 |
| amihud_illiq_30d | -0.22041 | 0.075818 | -0.19339 | 1 | -0.083169 |
| funding_rate_7d | 0.0087859 | 0.0027446 | 0.022555 | -0.083169 | 1 |

![correlation](correlation.png)

### 增量 IC（对其他因子正交化）

|  | inc_ic_mean | inc_icir | inc_t_hac |
|---|---|---|---|
| momentum_30d | 0.030818 | 0.13172 | 4.3426 |
| reversal_3d | 0.0042808 | 0.018252 | 0.60177 |
| max_30d | 0.062418 | 0.27745 | 9.1475 |
| amihud_illiq_30d | -0.028596 | -0.1234 | -4.0685 |
| funding_rate_7d | -0.010392 | -0.050974 | -1.6806 |

![quantile_nav](quantile_nav.png)

![ic_decay](ic_decay.png)

## 三、模型滚动合成比较（1 个模型）

|  | ic_mean | icir | t_hac | ls_ann_return | ls_sharpe | ls_max_drawdown | turnover_1_minus_corr | n_ic_obs | bt_total_return | bt_annualized_return | bt_sharpe | bt_max_drawdown | bt_turnover_ann | bt_avg_gross_leverage | bt_beta_to_market | bt_funding_pnl_total | bt_status |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| equal | 0.023992 | 0.11987 | 1.595 | — | — | — | 0.7298 | 156 | -0.4013 | -0.15718 | -1.0821 | -0.48116 | 4.8617 | 0.96021 | -0.017039 | 99638 | ok |

![model_comparison](model_comparison.png)

![ic_series](ic_series.png)

### 分段指标（训练 / 验证 / 样本外 OOS —— 严禁混读）

|  | ic_mean | icir | n_obs |
|---|---|---|---|
| ('equal', 'train') | 0.029981 | 0.16336 | 52 |
| ('equal', 'validation') | 0.027223 | 0.13444 | 53 |
| ('equal', 'oos') | 0.014527 | 0.068149 | 51 |
| ('equal', 'full_sample(非OOS)') | 0.023992 | 0.11987 | 156 |

- 说明：equal 无参数训练；icir/FM/ML 的 OOS 段得分只使用该段内每个决策日前已成熟的数据（滚动纪律）；全样本列另行标注。

## 四、组合回测（全样本）与 baseline 对照

|  | sharpe | max_drawdown | calmar |
|---|---|---|---|
| optimized__equal | -1.0821 | -0.48116 | -0.32666 |
| baseline__equal | -1.9288 | -0.94281 | -0.64333 |
| scenario__sensitivity | — | — | — |
| scenario__capacity | — | — | — |
| scenario__stress_native | — | — | — |

- 上表为**全样本（2023-2025）**，不是 OOS；OOS 见“分段业绩”。`baseline__*` 是不受参与率/换手约束的对照，其成本与换手不可成交，不能作为容量或收益结论。

![backtest_nav](backtest_nav.png)

## 五、场景敏感性（全样本 vs 2025 OOS）

### 全样本（2023-2025）

| scenario | status | total_return | sharpe | max_drawdown | turnover_ann | impact_total |
|---|---|---|---|---|---|---|
| base/equal | ok | -0.4013 | -1.0821 | -0.48116 | 4.8617 | 69078 |
| baseline_long_short/equal | ok | -0.93909 | -1.9288 | -0.94281 | 61.622 | 9.3085e+05 |
| sensitivity/base | ok | -0.4013 | -1.0821 | -0.48116 | — | 69078 |
| sensitivity/cost_x2 | ok | -0.46113 | -1.2584 | -0.52723 | — | 1.3343e+05 |
| sensitivity/delay_plus_1 | ok | -0.37088 | -0.92852 | -0.44105 | — | 84999 |
| sensitivity/universe_60 | ok | -0.4013 | -1.0821 | -0.48116 | — | 69078 |
| capacity/nav=1,000,000 | ok | -0.4013 | -1.0821 | -0.48116 | 4.8617 | 69078 |
| capacity/nav=10,000,000 | ok | -0.24928 | -1.3498 | -0.26788 | 1.827 | 4.079e+05 |
| stress/crash_20pct | ok | -0.37733 | — | -0.45961 | — | — |
| stress/crash_35pct | ok | -0.37126 | — | -0.45395 | — | — |
| stress/crash_50pct | ok | -0.34942 | — | -0.43468 | — | — |

- **各场景的 2025 OOS 指标尚未计算**：现有产物只保存了 base/baseline 的逐日账本；敏感性/容量/压力变体需定向重跑后补，在此之前不得把全样本场景数字当作 OOS。

![scenarios](scenarios.png)

- 敏感性场景主模型：equal；容量/成本/延迟/币池/压力各变体均为独立完整重跑（全样本）。
- 压力窗口为**类比冲击情景**（在价格路径上施加参数化冲击），不是 2020-03/2021-05/2022-05/2022-11 真实历史回放。

## 产物清单

- Markdown/HTML：report.md / report.html
- 机器可读：data/*.csv、data/*.json（含 resolved_config、meta（seed/依赖版本）、model_diagnostics、backtest_summary）
- 图：['ic_series.png', 'quantile_nav.png', 'ic_decay.png', 'correlation.png', 'model_comparison.png', 'backtest_nav.png', 'scenarios.png']