"""评估模块：标签构造、单因子评估、相关性与增量 IC、FDR。

公开接口（architecture.md 契约）
--------------------------------
- ``make_labels(bundle, horizon=7, execution_delay=1) -> DataFrame``
  MultiIndex(date, symbol)，列 return / excess_return / rank / entry_time /
  label_end / available_at。return 用执行开盘 open[T+delay] 至 N 日后退出价
  （open[T+delay+horizon]；若期间退市则用其最后可得收盘作为回收价）。
  available_at 取退出 bar 的发布时间，缺失时回退 label_end。
- ``evaluate_factor(factor, labels, loader, config) -> dict``
  键 summary / ic_series / quantile_returns / decay / turnover / stability，
  另含 diagnostics。
- ``factor_correlation(factors) -> DataFrame``（逐日 Spearman 均值）。
- ``incremental_ic(factor, labels, controls, loader, config) -> dict``
  对控制因子正交化后的增量 RankIC。
- ``fdr_adjust(pvals: pd.Series) -> pd.Series`` Benjamini-Hochberg。
- ``evaluate_factor_panel(factors, labels, loader, config) -> dict``
  批量评估 + 跨因子 FDR。
- ``hac_tstat(series, maxlags) -> tuple[t, p]``（Newey-West，公开便于复用）。
- ``default_config() -> dict``。

数值纪律
--------
- IC t 值用 HAC(Newey-West)，maxlags 默认 horizon-1（重叠标签）。
- 分层净值只用「不重叠调仓」：决策日按 horizon 间隔取样，组合收益为该期
  标签收益，逐期复利；不得把重叠 forward return 逐日连乘。
- 合成数据上的结果不能证明因子有效；summary 含 FDR 提示与 t>3 门槛标注。
- 行情/市值稳定性按 BTC 趋势（等权指数回退）与大中小市值三分位分别统计。

配置键（config['evaluation']）
------------------------------
ic.min_cross_section      10（当日共同样本少于该值不计 IC）
hac.maxlags               null -> horizon-1
quantiles.n_list          [3, 5]
quantiles.rebalance       'horizon'（不重叠，间隔=horizon 个标签日）
decay.horizons            [1, 3, 7, 14]
turnover.lags             [1, 5]
stability.trend_window    90
stability.bull_threshold  0.20   （窗口累计涨幅 > 20% 为牛）
stability.bear_threshold  -0.20
stability.mcap_terciles   True
stability.benchmark       'auto'（BTCUSDT/BTC/ETH 回退等权指数）
fdr.alpha                 0.05
annualization.days        365
label.default_horizon     7
label.default_execution_delay 1
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd
from scipy import stats as sps

__all__ = [
    "default_config",
    "evaluate_factor",
    "evaluate_factor_panel",
    "factor_correlation",
    "fdr_adjust",
    "hac_tstat",
    "incremental_ic",
    "make_labels",
]

_DEFAULT = {
    "ic": {"min_cross_section": 10},
    "hac": {"maxlags": None},
    "quantiles": {"n_list": [3, 5], "rebalance": "horizon"},
    "decay": {"horizons": [1, 3, 7, 14]},
    "turnover": {"lags": [1, 5]},
    "stability": {
        "trend_window": 90,
        "bull_threshold": 0.20,
        "bear_threshold": -0.20,
        "mcap_terciles": True,
        "benchmark": "auto",
    },
    "fdr": {"alpha": 0.05},
    "annualization": {"days": 365},
    "label": {"default_horizon": 7, "default_execution_delay": 1},
}


def default_config() -> dict:
    import copy

    return copy.deepcopy(_DEFAULT)


def _sub(config: dict | None) -> dict:
    """合并用户配置到默认值（深拷贝，避免跨调用共享嵌套 dict 串扰）。"""
    import copy

    cfg = copy.deepcopy(_DEFAULT)
    if config:
        user = config.get("evaluation", config) if isinstance(config, dict) else {}
        if isinstance(user, dict):
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **copy.deepcopy(v)}
                else:
                    cfg[k] = copy.deepcopy(v)
    # 兼容 yaml 中 quantiles 直接给 list：
    # - [3, 5]（整数 n） -> n_list=[3,5]
    # - [0.2,0.4,0.6,0.8]（分位边界）-> n_list=[5]（边界数+1 层）
    q = cfg.get("quantiles")
    if isinstance(q, (list, tuple)):
        vals = list(q)
        if all(isinstance(x, (int, np.integer)) and int(x) >= 2 for x in vals):
            cfg["quantiles"] = {
                "n_list": [int(x) for x in vals],
                "rebalance": "horizon",
            }
        else:
            cfg["quantiles"] = {"n_list": [len(vals) + 1], "rebalance": "horizon"}
    return cfg


def _bundle_of(loader):
    for attr in ("bundle", "_bundle"):
        b = getattr(loader, attr, None)
        if b is not None:
            return b
    return None


# --------------------------------------------------------------------------- #
# make_labels
# --------------------------------------------------------------------------- #
# 模块级缓存：同一 bundle 内容的多 horizon 标签与市场指数只构建一次。
# 键含内容指纹（prices 行哈希）：未来数据扰动测试会改变指纹从而真正重算，
# 不会用缓存命中掩盖泄漏；研究运行期 bundle 不可变时命中路径不变。
_LABELS_CACHE: dict[tuple, pd.DataFrame] = {}
_INDEX_CACHE: dict[tuple, pd.Series] = {}


def _bundle_stamp(bundle) -> int:
    """内容指纹：prices 与 meta 全行哈希（标签依赖退市元数据，必须一并纳入）。"""
    try:
        parts = [np.asarray([len(bundle.prices)])]
        for table in ("prices", "meta"):
            frame = getattr(bundle, table, None)
            if frame is None or not len(frame):
                parts.append(np.asarray([0]))
                continue
            hashed = pd.util.hash_pandas_object(
                frame.reset_index(drop=True), index=False
            ).to_numpy()
            parts.extend([np.asarray([len(hashed)]), hashed])
        return int(np.concatenate(parts).sum())
    except (AttributeError, TypeError, ValueError):
        return id(bundle)


def make_labels(
    bundle,
    horizon: int = 7,
    execution_delay: int = 1,
) -> pd.DataFrame:
    """构造带显式成熟时间的截面标签。

    - ``return``：open[T+delay] -> open[T+delay+horizon]（按日期表位置推进，
      缺失跳过）。
    - **提前结算仅限真实退市**：只有 meta 记录了 delisting_date 且退市事件
      日期 <= 计划退出日（dates[x]，样本外则以 entry+horizon 个日历日估计）
      的 symbol，才用其退市前最后可得收盘价结算；其余缺未来 open 的情况
      （含样本末尾 x 超界、未退市停牌）一律 NaN——不得把样本末端存活币的
      最后 close 当作回收价造成提前成熟。
    - ``excess_return``：return - 当日截面均值。
    - ``rank``：return 的截面百分位排名（0..1，越大越强）。
    - ``entry_time`` = open[T+delay] 所在日；``label_end`` = 退出日。
    - ``available_at``：退出 bar 的 available_at（PIT 发布时间），缺失回退 label_end。
      标签在 available_at 之后才可用于训练（combine 侧强制）。
    """
    if horizon < 1 or execution_delay < 0:
        raise ValueError("horizon>=1 and execution_delay>=0 required")
    cache_key = (id(bundle), _bundle_stamp(bundle), int(horizon), int(execution_delay))
    if cache_key in _LABELS_CACHE:
        return _LABELS_CACHE[cache_key]
    prices = bundle.prices
    if prices is None or len(prices) == 0:
        raise ValueError("bundle.prices is empty")
    p = prices.copy()
    p["date"] = pd.to_datetime(p["date"], utc=True)
    dates = pd.DatetimeIndex(sorted(p["date"].unique()))
    {d: i for i, d in enumerate(dates)}

    piv_open = p.pivot_table(
        index="date", columns="symbol", values="open", aggfunc="last"
    )
    piv_close = p.pivot_table(
        index="date", columns="symbol", values="close", aggfunc="last"
    )
    if "available_at" in p.columns:
        piv_avail = p.pivot_table(
            index="date", columns="symbol", values="available_at", aggfunc="max"
        )
    else:
        piv_avail = pd.DataFrame(
            index=piv_open.index, columns=piv_open.columns, dtype="datetime64[ns, UTC]"
        )

    rows = []
    list(piv_open.columns)
    # 退市事件：仅真实退市才允许提前结算
    delist: dict[str, pd.Timestamp] = {}
    meta = getattr(bundle, "meta", None)
    if meta is not None and "delisting_date" in getattr(meta, "columns", []):
        m = meta[meta["delisting_date"].notna()] if len(meta) else meta
        for sym, d in zip(m["symbol"], m["delisting_date"]):
            d = pd.Timestamp(d)
            prev = delist.get(sym)
            if prev is None or pd.isna(prev) or d > prev:
                delist[sym] = d
    for i, T in enumerate(dates):
        e = i + execution_delay
        x = i + execution_delay + horizon
        if e >= len(dates):
            continue
        entry_date = dates[e]
        exit_date = dates[x] if x < len(dates) else None
        # 计划退出日：样本内用日期表位置；样本外用日历估计
        planned_exit = (
            dates[x] if x < len(dates) else entry_date + pd.Timedelta(days=horizon)
        )
        sym_entry = piv_open.loc[entry_date]
        entry_prices = sym_entry.astype(float)
        valid_entry = entry_prices.dropna()
        if valid_entry.empty:
            continue
        recs = {}
        missing: dict[str, pd.Timestamp] = {}
        for sym in valid_entry.index:
            ep = float(valid_entry.loc[sym])
            if (
                exit_date is not None
                and sym in piv_open.columns
                and sym in piv_open.loc[exit_date].index
            ):
                xp = piv_open.loc[exit_date].get(sym, np.nan)
                if pd.notna(xp):
                    av = piv_avail.loc[exit_date].get(sym, pd.NaT)
                    recs[sym] = (float(xp) / ep - 1.0, exit_date, av)
                    continue
            # 缺未来 open：仅真实退市且事件 <= 计划退出日才提前结算
            d = delist.get(sym)
            if d is None or pd.isna(d) or d > planned_exit:
                # 未满 N 日又无退市事件：保留显式 NaN 行，禁止提前成熟。
                missing[sym] = planned_exit
                continue
            closes = (
                piv_close[sym].dropna()
                if sym in piv_close.columns
                else pd.Series(dtype=float)
            )
            closes = closes[
                (closes.index >= entry_date) & (closes.index <= min(d, planned_exit))
            ]
            if closes.empty:
                continue
            last_close = float(closes.iloc[-1])
            bar_date = closes.index[-1]
            av = (
                piv_avail[sym].get(bar_date, pd.NaT)
                if sym in piv_avail.columns
                else pd.NaT
            )
            recs[sym] = (last_close / ep - 1.0, bar_date, av)
        if not recs and not missing:
            continue
        ret = pd.Series({s: v[0] for s, v in recs.items()}, dtype=float)
        xs_mean = float(ret.mean()) if len(ret) else np.nan
        ranks = ret.rank(pct=True)
        for sym, (r, end_date, av) in recs.items():
            if end_date is None:
                end_date = dates[-1]
            if av is None or pd.isna(av):
                av = end_date
            rows.append(
                {
                    "date": T,
                    "symbol": sym,
                    "return": r,
                    "excess_return": r - xs_mean,
                    "rank": float(ranks.loc[sym]),
                    "entry_time": entry_date,
                    "label_end": end_date,
                    "available_at": pd.Timestamp(av),
                }
            )
        for sym, planned in missing.items():
            rows.append(
                {
                    "date": T,
                    "symbol": sym,
                    "return": np.nan,
                    "excess_return": np.nan,
                    "rank": np.nan,
                    "entry_time": entry_date,
                    "label_end": planned,
                    "available_at": pd.Timestamp(planned),
                }
            )
    labels = pd.DataFrame(rows)
    if labels.empty:
        return pd.DataFrame(
            columns=[
                "return",
                "excess_return",
                "rank",
                "entry_time",
                "label_end",
                "available_at",
            ]
        ).set_index(pd.MultiIndex.from_arrays([[], []], names=["date", "symbol"]))
    labels = labels.set_index(
        pd.MultiIndex.from_arrays(
            [labels["date"], labels["symbol"]], names=["date", "symbol"]
        )
    ).sort_index()
    out = labels[
        ["return", "excess_return", "rank", "entry_time", "label_end", "available_at"]
    ]
    _LABELS_CACHE[cache_key] = out
    return out


# --------------------------------------------------------------------------- #
# 统计工具
# --------------------------------------------------------------------------- #
def hac_tstat(series: pd.Series, maxlags: int | None = None) -> tuple[float, float]:
    """Newey-West HAC t/p 值（均值显著性）。maxlags<0 视为 0。"""
    s = series.dropna().astype(float)
    n = len(s)
    if n < 3:
        return (np.nan, np.nan)
    x = s.to_numpy()
    m = x.mean()
    e = x - m
    if maxlags is None:
        maxlags = 0
    maxlags = int(max(0, min(maxlags, n - 1)))
    g0 = float((e @ e) / n)
    v = g0
    for l in range(1, maxlags + 1):
        gl = float((e[l:] @ e[:-l]) / n)
        v += 2.0 * (1.0 - l / (maxlags + 1.0)) * gl
    if v <= 0:
        return (np.nan, np.nan)
    se = np.sqrt(v / n)
    t = m / se
    p = 2.0 * (1.0 - sps.t.cdf(abs(t), df=n - 1))
    return (float(t), float(p))


def _ic_one(y: pd.Series, x: pd.Series, min_cs: int) -> float:
    common = y.index.intersection(x.index)
    if len(common) < min_cs:
        return np.nan
    a = y.loc[common].astype(float)
    b = x.loc[common].astype(float)
    ok = a.notna() & b.notna()
    if ok.sum() < min_cs:
        return np.nan
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # 常数截面 spearmanr -> NaN
        rho, _ = sps.spearmanr(a[ok], b[ok])
    return float(rho) if np.isfinite(rho) else np.nan


def _ic_series(
    factor: pd.DataFrame, labels: pd.DataFrame, cfg: dict, col: str = "excess_return"
) -> pd.Series:
    """逐标签日 RankIC（因子值 vs 标签收益列）。"""
    min_cs = int(cfg["ic"]["min_cross_section"])
    y_by_date = dict(tuple(labels[col].groupby(level="date")))
    out = {}
    for T, y in y_by_date.items():
        if T not in factor.index:
            continue
        x = factor.loc[T].dropna()
        out[T] = _ic_one(y.droplevel("date"), x, min_cs)
    return pd.Series(out, dtype=float).sort_index()


def factor_correlation(factors: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """逐日截面 Spearman 相关的均值矩阵。"""
    names = [n for n, df in factors.items() if df is not None and len(df)]
    dates = sorted({d for df in factors.values() if df is not None for d in df.index})
    acc = {f"{a}|{b}": [] for i, a in enumerate(names) for b in names[i + 1 :]}
    for T in dates:
        cols = {}
        for n in names:
            df = factors[n]
            if T in df.index:
                s = df.loc[T].dropna()
                if len(s) >= 3:
                    cols[n] = s
        if len(cols) < 2:
            continue
        common = None
        for s in cols.values():
            common = s.index if common is None else common.intersection(s.index)
        for i, a in enumerate(names):
            for b in names[i + 1 :]:
                if a in cols and b in cols:
                    va = cols[a].reindex(common).astype(float)
                    vb = cols[b].reindex(common).astype(float)
                    if len(common) >= 3:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")  # 常数截面
                            rho, _ = sps.spearmanr(va, vb)
                        if np.isfinite(rho):
                            acc[f"{a}|{b}"].append(rho)
    mat = pd.DataFrame(np.eye(len(names)), index=names, columns=names)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            vals = acc.get(f"{a}|{b}", [])
            v = float(np.mean(vals)) if vals else np.nan
            mat.loc[a, b] = v
            mat.loc[b, a] = v
    return mat


def incremental_ic(
    factor: pd.DataFrame,
    labels: pd.DataFrame,
    controls: dict[str, pd.DataFrame],
    loader=None,
    config: dict | None = None,
) -> dict:
    """对控制因子逐日截面正交化后的增量 RankIC。

    返回 {'ic_series', 'ic_mean', 'ic_std', 'icir', 't_hac', 'p_hac'}。
    正交化：每期 OLS factor ~ 1 + controls（共同样本），取残差再算 RankIC。
    """
    cfg = _sub(config)
    min_cs = int(cfg["ic"]["min_cross_section"])
    y_by_date = dict(tuple(labels["excess_return"].groupby(level="date")))
    ctl_names = [n for n, df in (controls or {}).items() if df is not None]
    out = {}
    for T, y in y_by_date.items():
        if T not in factor.index:
            continue
        yv = y.droplevel("date").astype(float)
        xv = factor.loc[T].dropna().astype(float)
        parts = []
        ok = True
        for n in ctl_names:
            df = controls[n]
            if T not in df.index:
                ok = False
                break
            parts.append(df.loc[T].astype(float).rename(n))
        if not ok and ctl_names:
            continue
        X = pd.concat(parts, axis=1) if parts else None
        common = xv.index
        if X is not None:
            common = common.intersection(X.dropna(how="all").index)
        common = common.intersection(yv.dropna().index)
        if len(common) < min_cs:
            continue
        x = xv.reindex(common).to_numpy()
        scale = float(np.nanstd(x))
        if X is not None:
            C = X.reindex(common).to_numpy()
            C = np.column_stack([np.ones(len(C)), C])
            beta, *_ = np.linalg.lstsq(C, x, rcond=None)
            resid = x - C @ beta
        else:
            resid = x
        resid_scale = float(np.nanstd(resid))
        # 残差只剩浮点噪声（几乎被控制因子完全解释）时不存在增量信息：
        # 用相对尺度判定，避免把 1e-15 级噪声的秩相关当成真实 IC。
        if scale <= 1e-12 or resid_scale <= max(1e-12, 1e-6 * scale):
            out[T] = np.nan
            continue
        rs = pd.Series(resid, index=common)
        out[T] = _ic_one(yv, rs, min_cs)
    ics = pd.Series(out, dtype=float).sort_index()
    mean = float(ics.mean()) if len(ics) else np.nan
    sd = float(ics.std(ddof=0)) if len(ics) > 1 else np.nan
    icir = float(mean / sd) if sd and sd > 0 else np.nan
    t, p = hac_tstat(
        ics, maxlags=cfg["hac"]["maxlags"] if cfg["hac"]["maxlags"] is not None else 0
    )
    return {
        "ic_series": ics,
        "ic_mean": mean,
        "ic_std": sd,
        "icir": icir,
        "t_hac": t,
        "p_hac": p,
    }


def fdr_adjust(pvals: pd.Series) -> pd.Series:
    """Benjamini-Hochberg FDR 校正 p 值。"""
    p = pvals.dropna().astype(float).sort_values()
    m = len(p)
    if m == 0:
        return pd.Series(dtype=float)
    q = (p * m) / np.arange(1, m + 1)
    q = np.minimum.accumulate(q.to_numpy()[::-1])[::-1]
    q = pd.Series(np.clip(q, 0, 1.0), index=p.index).sort_index()
    return q


# --------------------------------------------------------------------------- #
# 行情 / 市值稳定性
# --------------------------------------------------------------------------- #
def _market_index(loader, dates: pd.DatetimeIndex, benchmark: str) -> pd.Series:
    stamp = (
        _bundle_stamp(_bundle_of(loader))
        if _bundle_of(loader) is not None
        else id(loader)
    )
    key = (id(loader), stamp, str(benchmark))
    cached = _INDEX_CACHE.get(key)
    if (
        cached is not None
        and cached.index.min() <= dates.min()
        and cached.index.max() >= dates.max()
    ):
        return cached.reindex(dates)
    bundle = _bundle_of(loader)
    end = (
        pd.Timestamp(bundle.prices["date"].max())
        if bundle is not None and len(bundle.prices)
        else dates[-1]
    )
    if True:
        prices = loader.get_table("prices", end)
        p = prices.copy()
        p["date"] = pd.to_datetime(p["date"], utc=True)
        close = p.pivot_table(
            index="date", columns="symbol", values="close", aggfunc="last"
        )
        close = close.sort_index()
        sym = None
        if benchmark != "equal":
            cands = [benchmark] if benchmark != "auto" else ["BTCUSDT", "BTC", "ETH"]
            for c in cands:
                if c in close.columns:
                    sym = c
                    break
        if sym is not None and close[sym].notna().sum() > 10:
            idx = close[sym]
        else:
            rets = close.pct_change()
            idx = (1.0 + rets.mean(axis=1, skipna=True)).cumprod().dropna()
        _INDEX_CACHE[key] = idx
    return idx.reindex(dates)


def _regime_labels(
    index: pd.Series, window: int, bull: float, bear: float
) -> pd.Series:
    tr = index / index.shift(window) - 1.0
    lab = pd.Series("chop", index=tr.index)
    lab[tr > bull] = "bull"
    lab[tr < bear] = "bear"
    return lab


# --------------------------------------------------------------------------- #
# evaluate_factor
# --------------------------------------------------------------------------- #
def _nav_including_initial(returns: pd.Series) -> pd.Series:
    """净值序列包含初始资金 1.0，回撤/收益都从起点开始计。"""

    nav = (1.0 + returns.fillna(0.0)).cumprod()
    if nav.empty:
        return nav
    initial = pd.Series([1.0], index=[nav.index[0] - pd.Timedelta(days=1)])
    return pd.concat([initial, nav])


def _quantile_panel(
    factor: pd.DataFrame, labels: pd.DataFrame, n_q: int, horizon: int, cfg: dict
) -> dict:
    """不重叠调仓的分层净值与多空指标。"""
    y = labels["return"]
    y_by_date = dict(tuple(y.groupby(level="date")))
    dts = sorted(y_by_date.keys())
    if not dts:
        return {"error": "no labels"}
    # 不重叠取样：每隔 horizon 个标签日取一次
    rebalance_dates = dts[:: max(1, horizon)]
    per_q: dict[int, list[float]] = {q: [] for q in range(n_q)}
    ends: list = []
    for T in rebalance_dates:
        yv = y_by_date[T].droplevel("date").astype(float)
        if T not in factor.index:
            continue
        x = factor.loc[T].dropna().astype(float)
        common = x.index.intersection(yv.dropna().index)
        if len(common) < max(5, n_q * 2):
            continue
        xv = x.reindex(common)
        yv2 = yv.reindex(common)
        try:
            q = pd.qcut(xv.rank(method="first"), n_q, labels=False)
        except ValueError:
            continue
        for k in range(n_q):
            sel = q == k
            if sel.any():
                per_q[k].append(float(yv2[sel].mean()))
        lb = labels.loc[T]
        ends.append(pd.Timestamp(lb["label_end"].max()))
    periods_per_year = 365.0 / max(1, horizon)
    out: dict = {"n_periods": len(ends), "period_returns": {}}
    navs = {}
    for k in range(n_q):
        r = pd.Series(per_q[k], index=ends[: len(per_q[k])], dtype=float)
        out["period_returns"][f"Q{k + 1}"] = r
        navs[k] = _nav_including_initial(r)
    out["nav"] = {f"Q{k + 1}": navs[k] for k in range(n_q)}
    ls = None
    if n_q - 1 in per_q and per_q.get(0) and len(per_q[0]) == len(per_q[n_q - 1]):
        ls = pd.Series(
            np.array(per_q[n_q - 1]) - np.array(per_q[0]),
            index=ends[: len(per_q[0])],
            dtype=float,
        )
    if ls is not None and len(ls):
        mu = float(ls.mean()) * periods_per_year
        sd = float(ls.std(ddof=0)) * np.sqrt(periods_per_year)
        nav = _nav_including_initial(ls)
        peak = nav.cummax()
        mdd = float((nav / peak - 1.0).min())
        out["long_short"] = {
            "ann_return": mu,
            "ann_vol": sd,
            "sharpe": float(mu / sd) if sd and sd > 0 else np.nan,
            "max_drawdown": mdd,
            "win_rate": float((ls > 0).mean()),
            "long_side": float(np.mean(per_q[n_q - 1])) if per_q[n_q - 1] else np.nan,
            "short_side": float(-np.mean(per_q[0])) if per_q[0] else np.nan,
            "series": ls,
            "nav": nav,
        }
    return out


def evaluate_factor(
    factor: pd.DataFrame,
    labels: pd.DataFrame,
    loader,
    config: dict,
) -> dict:
    """单因子评估。返回键：summary, ic_series, quantile_returns, decay,
    turnover, stability, diagnostics（数值/表格，不以字符串伪装数值）。"""
    cfg = _sub(config)
    diag: dict = {}
    horizon = int(cfg["label"]["default_horizon"])
    delay = int(cfg["label"]["default_execution_delay"])

    # --- RankIC --- #
    ics = _ic_series(factor, labels, cfg)
    n_obs = int(ics.notna().sum())
    ic_mean = float(ics.mean()) if n_obs else np.nan
    ic_std = float(ics.std(ddof=0)) if n_obs > 1 else np.nan
    icir = float(ic_mean / ic_std) if ic_std and ic_std > 0 else np.nan
    maxlags = cfg["hac"]["maxlags"]
    if maxlags is None:
        maxlags = horizon - 1
    t_hac, p_hac = hac_tstat(ics, maxlags)
    win_rate = float((ics > 0).mean()) if n_obs else np.nan

    # --- 分层（3/5 不重叠） --- #
    quant_out = {}
    for n_q in cfg["quantiles"]["n_list"]:
        quant_out[f"n={n_q}"] = _quantile_panel(factor, labels, int(n_q), horizon, cfg)

    # --- IC 衰减（多 horizon 标签重建；未提供 bundle 时降级） --- #
    decay = {}
    bundle = _bundle_of(loader)
    if bundle is not None and getattr(bundle, "prices", None) is not None:
        for h in cfg["decay"]["horizons"]:
            try:
                lb_h = make_labels(bundle, int(h), delay)
                dec_ics = _ic_series(factor, lb_h, cfg)
                decay[f"h={int(h)}"] = (
                    float(dec_ics.mean()) if dec_ics.notna().any() else np.nan
                )
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
            ) as e:  # pragma: no cover
                decay[f"h={int(h)}"] = np.nan
                diag.setdefault("decay_errors", {})[f"h={int(h)}"] = str(e)
    else:
        diag["decay"] = "loader.bundle unavailable; decay skipped"

    # --- 换手：相邻期排名相关性 --- #
    turnover = {}
    fidx = factor.index
    for lag in cfg["turnover"]["lags"]:
        cors = []
        pairs = 0
        for i in range(len(fidx) - lag):
            a = factor.iloc[i].dropna()
            b = factor.iloc[i + lag].dropna()
            common = a.index.intersection(b.index)
            if len(common) < 5:
                continue
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # 常数截面
                rho, _ = sps.spearmanr(a.reindex(common), b.reindex(common))
            if np.isfinite(rho):
                cors.append(rho)
                pairs += 1
        turnover[f"lag={int(lag)}"] = {
            "mean_rank_autocorr": float(np.mean(cors)) if cors else np.nan,
            "turnover_1_minus_corr": float(1.0 - np.mean(cors)) if cors else np.nan,
            "n_pairs": pairs,
        }

    # --- 稳定性：行情 / 市值 --- #
    stability: dict = {"regime": {}, "mcap_tercile": {}}
    try:
        fdates = pd.DatetimeIndex(sorted(set(ics.index) | set(factor.index)))
        idx = _market_index(loader, fdates, str(cfg["stability"]["benchmark"]))
        reg = _regime_labels(
            idx,
            int(cfg["stability"]["trend_window"]),
            float(cfg["stability"]["bull_threshold"]),
            float(cfg["stability"]["bear_threshold"]),
        )
        for regime in ("bull", "bear", "chop"):
            sel = ics[ics.index.isin(reg[reg == regime].index)]
            stability["regime"][regime] = {
                "ic_mean": float(sel.mean()) if sel.notna().any() else np.nan,
                "n_obs": int(sel.notna().sum()),
            }
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        diag["regime"] = f"unavailable: {e}"

    if cfg["stability"]["mcap_terciles"]:
        try:
            grouped: dict = {}
            for T, y in labels["excess_return"].groupby(level="date"):
                if T not in ics.index or pd.isna(ics.loc[T]):
                    continue
                if T not in factor.index:
                    continue
                mk = loader.get_table("market", T)
                mk = mk[mk["date"] <= T].sort_values("date")
                mk = mk.drop_duplicates("symbol", keep="last")
                mc = mk.set_index("symbol")["circ_mcap"].astype(float)
                x = factor.loc[T].dropna()
                common = x.index.intersection(y.droplevel("date").dropna().index)
                common = common.intersection(mc.dropna().index)
                if len(common) < 9:
                    continue
                size = pd.qcut(
                    mc.reindex(common).rank(method="first"),
                    3,
                    labels=["small", "mid", "big"],
                )
                for g in ("small", "mid", "big"):
                    sel = common[size == g]
                    if len(sel) >= 3:
                        rho, _ = sps.spearmanr(
                            x.reindex(sel), y.droplevel("date").reindex(sel)
                        )
                        if np.isfinite(rho):
                            grouped.setdefault(g, []).append(rho)
            for g, vals in grouped.items():
                stability["mcap_tercile"][g] = {
                    "ic_mean": float(np.mean(vals)),
                    "n_obs": len(vals),
                }
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            diag["mcap_stability"] = f"unavailable: {e}"

    summary = pd.Series(
        {
            "n_ic_obs": n_obs,
            "ic_mean": ic_mean,
            "ic_std": ic_std,
            "icir": icir,
            "ic_win_rate": win_rate,
            "t_hac": t_hac,
            "p_hac": p_hac,
            "hac_maxlags": maxlags,
            "fdr_note": "合成数据不可证明入库有效；|t|>3 且 BH-FDR 通过为硬性门槛",
        }
    )
    return {
        "summary": summary,
        "ic_series": ics,
        "quantile_returns": quant_out,
        "decay": pd.Series(decay, dtype=float) if decay else pd.Series(dtype=float),
        "turnover": {k: pd.Series(v) for k, v in turnover.items()},
        "stability": {
            "regime": pd.DataFrame(stability["regime"]).T
            if stability["regime"]
            else pd.DataFrame(),
            "mcap_tercile": pd.DataFrame(stability["mcap_tercile"]).T
            if stability["mcap_tercile"]
            else pd.DataFrame(),
        },
        "diagnostics": diag,
    }


def evaluate_factor_panel(
    factors: dict[str, pd.DataFrame],
    labels: pd.DataFrame,
    loader,
    config: dict,
) -> dict:
    """批量评估 + Benjamini-Hochberg FDR。

    返回 {'per_factor': {name: evaluate_factor(...)},
          'fdr': DataFrame(index=factor, columns=[t_hac, p_hac, p_fdr, pass_t3])}
    """
    per = {}
    for name, df in factors.items():
        per[name] = evaluate_factor(df, labels, loader, config)
    rows = {
        n: {
            "t_hac": r["summary"].get("t_hac", np.nan),
            "p_hac": r["summary"].get("p_hac", np.nan),
        }
        for n, r in per.items()
    }
    tab = pd.DataFrame(rows).T
    if len(tab) and tab["p_hac"].notna().any():
        tab["p_fdr"] = fdr_adjust(tab["p_hac"])
        tab["pass_t3"] = tab["t_hac"].abs() > 3.0
        alpha = float(_sub(config)["fdr"]["alpha"])
        tab["pass_fdr"] = tab["p_fdr"] <= alpha
    return {"per_factor": per, "fdr": tab}
