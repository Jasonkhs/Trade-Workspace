# 研究系统接口契约

> 历史设计文档：原独立目录现复制到 `okx_V4/factor_research/`。这里的独立性指
> Python 包、工作目录和离线研究运行边界；V4 接入方式见父目录
> `.agentdocs/workflow/done/261203-integrate-factor-research.md`。原项目与历史报告仍保留。

## 范围与目录

根目录为 `D:\Work\Trade\crypto-factor-lab`，独立于 FactorMining 和 okx 项目。Python 3.12；只做离线研究和模拟，不接交易、不读凭据。源需求是桌面《加密货币多因子量化体系 完整流程文件.md》的第 0–7 模块；真实 API 为可选后续。

使用根目录 Python packages：`data/ factors/ preprocess/ evaluation/ combine/ risk/ optimize/ backtest/ reports/`，入口 `main.py`，配置 `configs/default.yaml`，测试 `tests/`。配置采用普通嵌套 dict；不要创建另一套重复配置类。

## 数据契约与时间

- 所有时间均为带 UTC 时区的 pandas Timestamp。所有宽表 index=date、columns=symbol，唯一、排序，数值 float，缺失保留 NaN；不得 backward fill。
- `data/schema.py` 定义 `DataBundle` dataclass，字段 `prices, market, derivs, meta, unlocks` 均为长表 DataFrame。
- prices: date, symbol, open, high, low, close, volume_usd, available_at。
- market: date, symbol, circ_mcap, sector, available_at。
- derivs: date, symbol, funding_rate_8h, open_interest_usd, available_at。date 可以是 8 小时事件时间；资金费率每次事件计一次，不把日均费率当作一笔结算。
- meta: symbol, listing_date, perp_listing_date, delisting_date, is_stablecoin, is_wrapped, available_at；支持多版本记录，退市公告仅在公告 available_at 后用于决策。历史样本不能按最终存活状态全局过滤。
- unlocks: date, symbol, unlock_amount_next_30d, circ_supply, available_at。未来解锁计划允许使用，但其公布时间必须 <= as_of。
- `date` 为完成的 UTC 日线决策标签，信号使用标签 T 的完整收盘信息；执行禁止使用 close[T]，统一引用下一标签 open[T+1]。代码/报告须显式标注此离散事件约定，不把 next open 与 signal close 当作可无延迟成交的同一事件。若接真实数据，必须额外保留 bar_end 和 execution_time，并保证 execution_time > signal available_at；研究框架不得声称已经解决真实交易边界延迟。
- 同一 date,symbol 的修订按 available_at 筛选后取最新；先筛发布时间再去重，禁止先选最终版再过滤。
- 合成器退市日在日线中保留可结算终值/回收价（可接近零），之后不再交易。回测必须按实际持仓结算，不能因标的从币池消失而丢弃亏损。

## 公共接口（函数名与返回结构固定）

```python
# data/__init__.py 暴露下列接口
generate_synthetic(config: dict) -> DataBundle
class PITDataLoader:
    def __init__(self, bundle: DataBundle): ...
    def snapshot(self, as_of_date: pd.Timestamp) -> DataBundle: ...
    def get_table(self, name: str, as_of_date: pd.Timestamp) -> pd.DataFrame: ...
get_universe(loader: PITDataLoader, date: pd.Timestamp, config: dict) -> tuple[list[str], pd.DataFrame]
# 第二返回值为 symbol/reason/eligible 的审计表。

# factors/__init__.py
register_factor(name: str, category: str, direction: int, **metadata)
compute_factors(loader: PITDataLoader, dates: pd.DatetimeIndex, config: dict) -> dict[str, pd.DataFrame]
# 元数据至少 dependencies/lookback/economic_rationale/leakage_risk/version。
# 原始值方向仅在 preprocess 统一一次，不能因评估表现反转。

# preprocess/__init__.py
preprocess_factors(factors: dict[str, pd.DataFrame], loader: PITDataLoader,
                   config: dict) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]
# 返回标准化值和原始可用性覆盖布尔表。按当天历史币池做横截面处理。

# evaluation/__init__.py
make_labels(bundle: DataBundle, horizon: int = 7, execution_delay: int = 1) -> pd.DataFrame
# labels 为 MultiIndex(date,symbol)，列 return/excess_return/rank/entry_time/
# label_end/available_at。return 用执行开盘至 N 日后退出价；成熟时间含执行延迟。
evaluate_factor(factor: pd.DataFrame, labels: pd.DataFrame,
                loader: PITDataLoader, config: dict) -> dict
# 返回 summary, ic_series, quantile_returns, decay, turnover, stability。
# 各项为 dict/DataFrame/Series，不用字符串伪装数值结果。
factor_correlation(factors: dict[str, pd.DataFrame]) -> pd.DataFrame

# combine/__init__.py
combine(factor_z_dict: dict[str, pd.DataFrame], date: pd.Timestamp,
        method: str = 'equal', *, labels: pd.DataFrame | None = None,
        loader: PITDataLoader | None = None, config: dict | None = None) -> pd.Series
# method 为 equal/icir/fama_macbeth/lightgbm。
# 训练只能 labels.available_at <= date，标签区间 purge/embargo 同时应用；
# LightGBM 解释可用原生 pred_contrib（TreeSHAP）避免强制依赖 shap。

# risk/__init__.py
estimate_risk(loader: PITDataLoader, date: pd.Timestamp,
              symbols: list[str], config: dict) -> dict
# 返回 covariance(DataFrame), exposures(DataFrame), factor_covariance(DataFrame),
# specific_variance(Series), beta(Series), diagnostics(dict)。

# optimize/__init__.py
optimize_portfolio(alpha: pd.Series, risk: dict, previous_weights: pd.Series,
                   adv: pd.Series, shortable: pd.Series, sectors: pd.Series,
                   funding: pd.Series, nav: float, config: dict) -> dict
# 返回 weights(Series), status(str), diagnostics(dict)。
# ADV 的美元单位必须除以 NAV 转为权重；参与率约束施加于交易量 abs(w-w_prev)。
# 需保留 previous_weights 中待平仓标的，不可因退出币池而删去持仓。
# 不可行降级必须保留硬风险约束；允许降低目标、降杠杆或现金，不可静默超限。

# backtest/__init__.py
run_backtest(loader: PITDataLoader, scores: pd.DataFrame, config: dict,
             portfolio_method: str = 'optimized') -> dict
# 返回 ledger(DataFrame), positions(DataFrame), trades(DataFrame), metrics(dict),
# attribution(DataFrame), diagnostics(dict)。基线也必须报告真实约束违规。

# reports/__init__.py
write_report(results: dict, output_dir: str | Path, config: dict) -> dict[str, str]
# 保存报告、图、机器可读账本和配置/随机种子/依赖版本。
```

## 核心数值纪律

- 缺失覆盖率使用填零之前的观察；市值因子对自身市值中性化会被消灭，必须明确将其用作风险因子或为该因子豁免自中性化，并说明选择。
- 普通分层重叠 N 日 forward returns 不可直接逐日连乘冒充交易净值。评估可报告重叠 IC，但分层净值用不重叠调仓或逐日持仓。
- IC t 值至少给 HAC 或清楚标注重叠样本问题；报告 FDR/硬性 t>3 门槛，合成数据不能证明因子入库有效。
- 协方差对称 PSD，缺历史时明确降级；检查求解状态、有限值及约束残差。
- funding 支出为 signed_notional * funding_rate；正费率多头支付、空头收取。交易手续费按实际成交绝对名义本金计。
- 净值账本用现金/单位数量或等价严格自融资公式处理权重漂移；不可每日免费恢复目标权重。
- 强平用 high/low 对持仓方向不利的场景检验，记录触发时间、清算成本和剩余权益。净值<=0终止，不允许复活。
- 历史事件压力测试仅为类比冲击情景，不标称已回放真实历史。

## 分工和交接

阶段1：DeepSeek 仅 data/、factors/、configs/default.yaml、依赖清单；GLM 仅 preprocess/、evaluation/、combine/。测试由独立测试者补充，双方可运行现有测试，不越权改其他模块。

阶段2：DeepSeek 仅 risk/、optimize/、backtest/；GLM 仅 reports/、main.py、README.md、后续配置整合及 .agentdocs 文档。阶段1配置完成后才移交 GLM。接口变更需先报协调者。

独立审查/测试者负责 tests/ 和验收记录，不修改业务实现；缺陷交回原所有者修复。任何执行者均不得修改 FactorMining/okx 项目，不创建交易 API 连接，不读取凭据。

## 验收

` .venv\Scripts\python.exe -m pytest -q tests `；` .venv\Scripts\python.exe main.py --config configs/default.yaml `（入口参数由 GLM 实现此契约）。

必须覆盖：8因子已知答案与未来数据扰动不变；延迟公布和修订 PIT；历史退市币池；上市90天与合约上线边界；重叠标签成熟筛选/Purged Embargo；多空费率符号及精确事件数量；手续费/NAV对账；单币/Beta/美元/板块/参与率/换手约束；风险PSD及退化样本；求解失败安全降级；退市归零及强平；固定种子可复现；四种合成比较、压力/容量/成本翻倍/额外延迟/币池敏感性产物。

全部使用合成数据，仅验证工程正确性，不能对真实收益或上线就绪作肯定结论。
