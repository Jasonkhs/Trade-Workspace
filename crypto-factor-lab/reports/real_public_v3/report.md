# 加密货币截面多因子研究系统 —— 研究报告

生成时间：2026-11-27T12:35:08.696135+00:00　运行时长：214.5s　数据源：binance　样本：1095 天 × 30 币（2023-01-02 ~ 2025-12-31）

## ⚠️ 结论边界（必读）

- 本报告基于 Binance 公开归档（USDT 线性永续日线 + 该合约真实 funding）的可核验基线：数据链路与口径可复现，但不证明策略盈利、因子有效性或上线就绪。
- 标的池为 liq_adv_2022-09_2022-12_top30 冻结 cohort（30 个合约，含其后离场者、不补新人），是初始时点流动性池，不是全市场动态 top100，也不是市值池。
- 无 PIT 市值/OI/解锁来源：size_log_mcap, oi_mcap_change_7d, unlock_30d_ratio 已停用；size 中性化、市值加权、sector 历史去均值均禁用，仅 zscore + 截距；market/unlocks 为空表，未用任何合成值填补。
- 执行时点为研究观测假设：信号 bar_end 之后使用下一根日线 open（配置 execution_delay_days），不是实测交易所发布延迟；实盘滑点/费率/对手方/强平未经真实验证。
- 全样本与样本外(OOS)指标必须分开读：分段结果按冻结日期切分，全样本数字不得表述为 OOS。

## 运行元信息

- 随机种子：20261126；配置文件：configs\real_binance_v3.yaml
- 依赖版本：{'pandas': '3.1.1', 'numpy': '2.5.5', 'scipy': '1.18.1', 'lightgbm': '4.7.0', 'statsmodels': '0.15.0', 'matplotlib': '3.11.2', 'PyYAML': '6.0.4', 'scikit-learn': '1.9.1', 'pyarrow': 'not-installed'}
- 运行状态：fix_revalidation；配置版本：v3；config sha256：fabafccd6649a5fa396bb46bd8b68a9e6eeb12898011312808b2e45325445ff9
- 运行性质：revalidation_after_zero_volume_fix（OOS 已见，禁止参数优化/方向翻转）
- 本运行属于**已见 OOS 后的纠错复核**：只修资金费/退市/分段口径，未做任何参数优化或因子方向翻转；不得表述为“全新未见样本外”。
- 分段划分：{'train': ('2023-01-02', '2023-12-31'), 'validation': ('2023-12-31', '2024-12-31'), 'oos': ('2024-12-31', '2025-12-31')}（train/validation/oos，按日期序；边界闭区间）

## 数据与口径（真实公开数据运行）

- 数据源：Binance 公开归档（USDT 线性永续日线 + 真实 funding）；公开归档；全部 ZIP 通过 .CHECKSUM sha256 校验（缺校验即失败）。
- 标的池：liq_adv_2022-09_2022-12_top30；规则：uma archive full enumeration; standard USDT perp only; 4 monthly keys present; 2022-12 quote_volume top30; benchmark added outside the pool; no future-performance ranking；入选 30 个（含基准 BTCUSDT）。
- 池内合约：BTCUSDT, ETHUSDT, DOGEUSDT, BNBUSDT, XRPUSDT, LTCUSDT, SOLUSDT, AXSUSDT, MASKUSDT, MATICUSDT, APEUSDT, LINKUSDT, CHZUSDT, BNXUSDT, FTMUSDT, DYDXUSDT, ETCUSDT, ADAUSDT, WAVESUSDT, OCEANUSDT, EOSUSDT, DOTUSDT, OPUSDT, FILUSDT, RENUSDT, BANDUSDT, NEARUSDT, AVAXUSDT, RLCUSDT, GMTUSDT
- 身份复用静态排除（不按未来价格优选）：LUNA2USDT（LUNA2 为过渡 symbol，与 LUNAUSDT 存在同一资产双记录）；LUNAUSDT（旧 LUNA（后更名 LUNC）与 Terra 2.0 LUNA 共用 symbol，归档序列跨 rename）
- 覆盖：30 个合约、33649 根日线、108069 条 8h funding；坏 OHLC 0 条、缺口合约 1 个。
- 末端提前结束：BNXUSDT, EOSUSDT, FTMUSDT, MATICUSDT, OCEANUSDT, RENUSDT, WAVESUSDT（疑为改名/迁移），按最后 close 结算；未纳入后继合约。
- 执行时点（研究观测假设，非实测延迟）：检查 33587 个 (bar, 执行日) 组合，最小间隔 24.0 小时，严格晚于 signal availability=True。
- 资金费保留**全部真实结算事件**（现金流用原始每事件费率，不缩放）：raw 108069 → ingested 108069；区间分布 {'8.0': 105192, '2.0': 99, '4.0': 1779, '1.0': 999}。`rate_per_8h` 仅供因子归一（= 原始费率 × 8 / interval）。
- **归档异常（已标记，未静默使用）**：7 个合约在价格序列结束后仍输出常数资金费占位值（MATICUSDT, BNXUSDT, FTMUSDT, WAVESUSDT, OCEANUSDT, EOSUSDT），零成交额尾部共 2170 个 bar 已从价格序列截断。
  - MATICUSDT：价格止于 2024-09-05，资金费续到 2025-12-31，端点后 1445 条且常数占位=True；事件序列哈希 087dfba1a19951c5（按 symbol 独立）
  - BNXUSDT：价格止于 2025-03-18，资金费续到 2025-06-19，端点后 554 条且常数占位=True；事件序列哈希 08118760c08e1b62（按 symbol 独立）
  - FTMUSDT：价格止于 2025-01-07，资金费续到 2025-06-19，端点后 488 条且常数占位=True；事件序列哈希 3d7dc45e1da2e04e（按 symbol 独立）
  - WAVESUSDT：价格止于 2024-06-12，资金费续到 2025-06-19，端点后 1114 条且常数占位=True；事件序列哈希 647a17358eddc194（按 symbol 独立）
  - OCEANUSDT：价格止于 2024-06-26，资金费续到 2025-06-19，端点后 1072 条且常数占位=True；事件序列哈希 c7c943a346c9117c（按 symbol 独立）
  - EOSUSDT：价格止于 2025-05-22，资金费续到 2025-12-31，端点后 669 条且常数占位=True；事件序列哈希 ed1c876f62b62ba8（按 symbol 独立）
- 断档/单位跳变：1 处；旧 segment 以最后 close 结算、新 segment 视为新上市（不把跳变当收益）。
  - BNXUSDT：2023-02-01 → 2023-02-23，价格比 54，疑似单位跳变=True
- 已知口径风险（审查中，未在本报告内修正）：
  - 退市/断档按“末根 bar 次日缺价后结算”的显式假设；断档旧段按最后 close 结算，不把价格单位跳变当收益。
  - 零回收是同一信号/成本下的真实引擎重跑，结算记录见 zero_recovery.json，空头在零回收下为正收益。
  - 资金费保留全部真实结算事件，非 8h 事件不删除；缺失日期为质量告警，不等于 0 费率。

### 分段业绩（冻结划分，策略 vs BTC）

|  | index | total_return | annualized_return | vol | sharpe | max_drawdown | n_returns | start_anchor |
|---|---|---|---|---|---|---|---|---|
| 0 | train | -0.1215730797437975 | -0.12188583709634604 | 0.13731865957026204 | -0.8777168837684113 | -0.18900856080377426 | 364 | 2023-01-02 |
| 1 | validation | -0.15544739565155985 | -0.15505745405187732 | 0.16503511404389773 | -0.9380646942229337 | -0.2814744453508613 | 366 | 2024-01-01 |
| 2 | oos | -0.14380101250016164 | -0.14380101250016164 | 0.11302704182856482 | -1.3169183831102569 | -0.1729667840975645 | 365 | 2025-01-01 |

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
| momentum_30d | 1 |
| reversal_3d | 1 |
| max_30d | 1 |
| amihud_illiq_30d | 1 |
| funding_rate_7d | 0.99906 |

## 二、单因子评估（全样本，非 OOS）

|  | ic_mean | icir | t_hac | p_hac | ic_win_rate | n_ic_obs |
|---|---|---|---|---|---|---|
| momentum_30d | 0.020226817950009468 | 0.0746900356501975 | 1.2440449214297653 | 0.213751472808009 | 0.5246800731261426 | 1087 |
| reversal_3d | 0.013376122681453849 | 0.04924131830603768 | 1.1117423308810082 | 0.2664950056267661 | 0.5219378427787934 | 1087 |
| max_30d | 0.0886610667244852 | 0.35787104697533567 | 5.943372657216067 | 3.757645083979355e-09 | 0.6279707495429616 | 1087 |
| amihud_illiq_30d | -0.1138872338555484 | -0.34888170179310857 | -5.490610259581036 | 4.985794799239329e-08 | 0.37294332723948814 | 1087 |
| funding_rate_7d | 0.0182717969466276 | 0.08422922962275176 | 1.3953913497517112 | 0.1631831150017513 | 0.5411334552102377 | 1087 |

### 多重检验（BH-FDR 与 |t|>3 硬门槛）

|  | t_hac | p_hac | p_fdr | pass_t3 | pass_fdr |
|---|---|---|---|---|---|
| momentum_30d | 1.244 | 0.21375 | 0.2665 | False | False |
| reversal_3d | 1.1117 | 0.2665 | 0.2665 | False | False |
| max_30d | 5.9434 | 3.7576e-09 | 1.8788e-08 | True | True |
| amihud_illiq_30d | -5.4906 | 4.9858e-08 | 1.2464e-07 | True | True |
| funding_rate_7d | 1.3954 | 0.16318 | 0.2665 | False | False |

### 因子相关性

|  | momentum_30d | reversal_3d | max_30d | amihud_illiq_30d | funding_rate_7d |
|---|---|---|---|---|---|
| momentum_30d | 1 | 0.013577 | -0.28363 | -0.22206 | 0.010508 |
| reversal_3d | 0.013577 | 1 | 0.015177 | 0.077292 | 0.0016363 |
| max_30d | -0.28363 | 0.015177 | 1 | -0.1961 | 0.014322 |
| amihud_illiq_30d | -0.22206 | 0.077292 | -0.1961 | 1 | -0.10479 |
| funding_rate_7d | 0.010508 | 0.0016363 | 0.014322 | -0.10479 | 1 |

![correlation](correlation.png)

### 增量 IC（对其他因子正交化）

|  | inc_ic_mean | inc_icir | inc_t_hac |
|---|---|---|---|
| momentum_30d | 0.035823 | 0.15265 | 5.033 |
| reversal_3d | 0.0057042 | 0.024722 | 0.81509 |
| max_30d | 0.069272 | 0.31232 | 10.297 |
| amihud_illiq_30d | -0.023535 | -0.10101 | -3.3302 |
| funding_rate_7d | -0.011006 | -0.053519 | -1.7645 |

![quantile_nav](quantile_nav.png)

![ic_decay](ic_decay.png)

### 行情稳定性（IC 均值：牛/熊/震荡）

- momentum_30d: {'bull': '0.031', 'bear': '0.045', 'chop': '0.012'}
- reversal_3d: {'bull': '-0.005', 'bear': '-0.013', 'chop': '0.026'}
- max_30d: {'bull': '0.083', 'bear': '0.182', 'chop': '0.088'}
- amihud_illiq_30d: {'bull': '-0.130', 'bear': '-0.085', 'chop': '-0.105'}
- funding_rate_7d: {'bull': '0.030', 'bear': '0.010', 'chop': '0.011'}

## 三、模型滚动合成比较（1 个模型）

|  | ic_mean | icir | t_hac | ls_ann_return | ls_sharpe | ls_max_drawdown | turnover_1_minus_corr | n_ic_obs | bt_total_return | bt_annualized_return | bt_sharpe | bt_max_drawdown | bt_turnover_ann | bt_avg_gross_leverage | bt_beta_to_market | bt_funding_pnl_total | bt_status |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| equal | 0.03069 | 0.14659 | 2.0723 | — | — | — | 0.7405 | 156 | -0.36481 | -0.14039 | -1.002 | -0.42717 | 5.3547 | 0.8306 | 0.0021126 | 1.058e+05 | ok |

![model_comparison](model_comparison.png)

![ic_series](ic_series.png)

### 分段指标（训练 / 验证 / 样本外 OOS —— 严禁混读）

|  | ic_mean | icir | n_obs |
|---|---|---|---|
| ('equal', 'train') | 0.034091 | 0.17628 | 52 |
| ('equal', 'validation') | 0.036421 | 0.17818 | 53 |
| ('equal', 'oos') | 0.021266 | 0.092915 | 51 |
| ('equal', 'full_sample(非OOS)') | 0.03069 | 0.14659 | 156 |

- 说明：equal 无参数训练；icir/FM/ML 的 OOS 段得分只使用该段内每个决策日前已成熟的数据（滚动纪律）；全样本列另行标注。

## 四、组合回测（全样本）与 baseline 对照

|  | sharpe | max_drawdown | calmar |
|---|---|---|---|
| optimized__equal | -1.002 | -0.42717 | -0.32865 |
| baseline__equal | -1.9475 | -0.9425 | -0.64492 |
| scenario__sensitivity_cost_x2 | -1.194 | -0.47966 | -0.35487 |
| scenario__sensitivity_delay_plus_1 | -0.83718 | -0.4013 | -0.32175 |
| scenario__capacity | — | — | — |
| scenario__stress_native | — | — | — |
| scenario__zero_recovery | -1.0926 | -0.47819 | -0.34691 |

- 上表为**全样本（2023-2025）**，不是 OOS；OOS 见“分段业绩”。`baseline__*` 是不受参与率/换手约束的对照，其成本与换手不可成交，不能作为容量或收益结论。

## 五、场景敏感性（全样本 vs 2025 OOS）

### 全样本（2023-2025）

| scenario | status | total_return | sharpe | max_drawdown | turnover_ann | impact_total | oos_return | oos_sharpe | oos_max_drawdown | oos_n_returns |
|---|---|---|---|---|---|---|---|---|---|---|
| base/equal | ok | -0.36481 | -1.002 | -0.42717 | 5.3547 | 71317 | -0.1438 | -1.3169 | -0.17297 | 365 |
| baseline_long_short/equal | ok | -0.93969 | -1.9475 | -0.9425 | 62.73 | 1.0445e+06 | -0.58665 | -2.2598 | -0.63423 | 365 |
| sensitivity/cost_x2 | ok | -0.42866 | -1.194 | -0.47966 | 5.4742 | 1.3749e+05 | -0.16525 | -1.4881 | -0.19446 | 365 |
| sensitivity/delay_plus_1 | ok | -0.3395 | -0.83718 | -0.4013 | 5.9344 | 87787 | -0.14978 | -1.1078 | -0.19729 | 365 |
| zero_recovery | ok | -0.41968 | -1.0926 | -0.47819 | 5.4582 | 69248 | -0.099 | -0.80422 | -0.1444 | 365 |

### 2025 OOS（仅 2025-01-01 起的净值切片）

| scenario | status | oos_return | oos_sharpe | oos_max_drawdown | oos_n_returns |
|---|---|---|---|---|---|
| base/equal | ok | -0.1438 | -1.3169 | -0.17297 | 365 |
| baseline_long_short/equal | ok | -0.58665 | -2.2598 | -0.63423 | 365 |
| sensitivity/cost_x2 | ok | -0.16525 | -1.4881 | -0.19446 | 365 |
| sensitivity/delay_plus_1 | ok | -0.14978 | -1.1078 | -0.19729 | 365 |
| zero_recovery | ok | -0.099 | -0.80422 | -0.1444 | 365 |

![scenarios](scenarios.png)

- 敏感性场景主模型：equal；容量/成本/延迟/币池/压力各变体均为独立完整重跑（全样本）。
- 压力窗口为**类比冲击情景**（在价格路径上施加参数化冲击），不是 2020-03/2021-05/2022-05/2022-11 真实历史回放。

### 零回收场景（同一信号与成本，真实引擎重跑）

- 结算笔数：8；base 2025 OOS：-0.14380101250016164；zero 2025 OOS：-0.09900033805904662；OOS 差额：0.04480067444111502
- 结算假设：zero 场景只改退市结算价，不改信号/成本；结算发生在末根 bar 次日缺价时，空头在零回收下为正收益
| symbol | date | units | last_close | price | recovery_mode | cost_usd | settlement_pnl_usd |
|---|---|---|---|---|---|---|---|
| BNXUSDT | 2023-02-02 | -35.938 | 85.59 | 0 | zero | 0 | 3076 |
| WAVESUSDT | 2024-06-13 | 25427 | 1.3355 | 0 | zero | 0 | -33958 |
| OCEANUSDT | 2024-06-27 | 45642 | 0.707 | 0 | zero | 0 | -32269 |
| MATICUSDT | 2024-09-06 | -27165 | 0.3846 | 0 | zero | 0 | 10448 |
| RENUSDT | 2024-12-05 | 1.1076e+06 | 0.048 | 0 | zero | 0 | -53164 |
| FTMUSDT | 2025-01-08 | -6709.9 | 0.7702 | 0 | zero | 0 | 5168 |
| BNXUSDT | 2025-03-19 | -4058 | 2 | 0 | zero | 0 | 8116 |
| EOSUSDT | 2025-05-23 | -19729 | 0.746 | 0 | zero | 0 | 14718 |

## 产物清单

- Markdown/HTML：report.md / report.html
- 机器可读：data/*.csv、data/*.json（含 resolved_config、meta（seed/依赖版本）、model_diagnostics、backtest_summary）
- 图：['ic_series.png', 'quantile_nav.png', 'ic_decay.png', 'correlation.png', 'model_comparison.png', 'scenarios.png']