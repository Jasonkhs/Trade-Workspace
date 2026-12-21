"""预处理模块：按日 PIT 币池的截面预处理管线。

公开接口（architecture.md 契约）
--------------------------------
- ``preprocess_factors(factors, loader, config) -> (z_dict, coverage_dict)``
  返回标准化值与「填零之前的原始可用性」布尔覆盖表。方向在此统一一次。
- ``winsorize_cross_section(s, cfg)``
- ``neutralize_cross_section(y, log_mcap, sectors, cfg)``
- ``zscore_cross_section(s, cfg)``
- ``default_config() -> dict``：本模块全部配置键的默认值（供 yaml 集成）。

设计要点
--------
1. 币池：每个因子日期 T，用 ``loader.get_table('market', T)`` 取当时可得的
   市值/板块横截面（PIT），仅在该币池内做截面处理；不在币池中的值置 NaN。
2. 覆盖率使用「填零之前」的原始观察（architecture 数值纪律）。
3. 中性化：对 log 市值 + 板块哑变量做截面回归取残差；币数 <
   ``neutralization.min_symbols_for_sector``(默认80) 时自动降级为仅市值中性。
   市值类因子（默认 ``log_mcap``）豁免自中性化（否则被消灭），仅作风险因子
   用途说明见模块文档与 handoff。
4. 顺序：缩尾 -> 缺失填0(带覆盖标记) -> 中性化(可豁免) -> 标准化 -> 方向统一。
5. 无未来函数：所有截面统计只用当日横截面，不做任何跨日回填/中心化。

配置键（config['preprocess']，均可在 default_config() 中查看）
-------------------------------------------------------------
winsorize.method      'quantile'|'mad'（默认 quantile）
winsorize.lower       0.01
winsorize.upper       0.99
winsorize.mad_k       3.0
missing.fill          0.0
neutralization.enabled            True
neutralization.min_symbols_for_sector 80
neutralization.exempt_factors     ['log_mcap']（豁免自中性化的因子名列表）
neutralization.ridge_floor        1e-8（哑变量共线时的岭兜底）
standardize.method    'zscore'|'rank_norm'（默认 zscore）
directions            {factor_name: +1|-1}，默认 +1；方向仅在此统一一次
universe.min_cross_section  10（当日币池小于该值则输出全 NaN 并记录诊断）
"""

from __future__ import annotations

import warnings

import numpy as np
import pandas as pd

__all__ = [
    "PREPROCESS_DIAGNOSTICS_KEY",
    "default_config",
    "neutralize_cross_section",
    "preprocess_factors",
    "winsorize_cross_section",
    "zscore_cross_section",
]

PREPROCESS_DIAGNOSTICS_KEY = "preprocess_diagnostics"

_DEFAULT = {
    "winsorize": {"method": "quantile", "lower": 0.01, "upper": 0.99, "mad_k": 3.0},
    "missing": {"fill": 0.0},
    "neutralization": {
        "enabled": True,
        "min_symbols_for_sector": 80,
        # 市值类因子豁免自中性化（否则被自中性化消灭）：同时覆盖
        # 契约占位名 log_mcap 与 DeepSeek 实际因子名 size_log_mcap
        "exempt_factors": ["log_mcap", "size_log_mcap"],
        "ridge_floor": 1e-8,
    },
    "standardize": {"method": "zscore"},
    "directions": {},
    "universe": {"min_cross_section": 10},
}


def default_config() -> dict:
    """返回 preprocess 子树默认配置（深拷贝）。"""
    import copy

    return copy.deepcopy(_DEFAULT)


def _sub(config: dict | None) -> dict:
    """合并用户配置到默认值（深拷贝，避免跨调用共享嵌套 dict 串扰）。"""
    import copy

    cfg = copy.deepcopy(_DEFAULT)
    if config:
        user = config.get("preprocess", config) if isinstance(config, dict) else {}
        if isinstance(user, dict):
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k] = {**cfg[k], **v}
                else:
                    cfg[k] = copy.deepcopy(v)
    return cfg


def _universe_symbols(
    loader, date: pd.Timestamp, config: dict
) -> tuple[list[str], pd.DataFrame]:
    """当日 PIT 币池：调用 data.get_universe 排除稳定币/包装币/新上市等。
    data 模块由协作方实现；此处按契约懒导入。返回 (symbols, 审计表)。"""
    try:
        from data import get_universe
    except ImportError as e:  # pragma: no cover
        raise ImportError(
            "preprocess 依赖 data.get_universe（契约接口，由 data 模块提供）"
        ) from e
    return get_universe(loader, date, config)


def _registry_directions() -> dict:
    """从 factors 注册表读取各因子注册方向（契约：原始方向仅在 preprocess
    统一一次）。兼容多种注册表容器形态；找不到方向信息时返回空 dict，
    全部默认 +1。配置 ``preprocess.directions`` 可覆盖注册方向。"""
    try:
        import factors as _f
    except ImportError:
        return {}
    registry = None
    for attr in ("FACTOR_REGISTRY", "REGISTRY", "factor_registry", "registry"):
        obj = getattr(_f, attr, None)
        if isinstance(obj, dict) and obj:
            registry = obj
            break
    if registry is None:
        for fn_name in ("get_registry", "get_factor_registry", "all_factors"):
            fn = getattr(_f, fn_name, None)
            if callable(fn):
                try:
                    obj = fn()
                except (TypeError, ValueError, AttributeError):
                    continue
                if isinstance(obj, dict) and obj:
                    registry = obj
                    break
    out = {}
    if registry is None:
        return out
    for name, meta in registry.items():
        d = None
        if isinstance(meta, dict):
            d = meta.get("direction")
        elif meta is not None:
            d = getattr(meta, "direction", None)
        if d is not None:
            try:
                out[str(name)] = int(d)
            except (TypeError, ValueError):
                continue
    return out


def _daily_market(loader, date: pd.Timestamp) -> pd.DataFrame:
    """截至 date 的 PIT 市值/板块：每个 symbol 取「最近已知」记录
    （available_at <= date 的全部行中 date 最大者），晚发布的当日数据
    缺失时回退最近已知值，绝不使用未来修订。"""
    tbl = loader.get_table("market", date)
    if tbl is None or len(tbl) == 0:
        return pd.DataFrame(columns=["circ_mcap", "sector"])
    t = tbl[tbl["date"] <= date].sort_values("date")
    t = t.drop_duplicates(subset=["symbol"], keep="last")
    return t.set_index("symbol")[["circ_mcap", "sector"]]


def winsorize_cross_section(s: pd.Series, cfg: dict) -> pd.Series:
    """截面缩尾：quantile(默认1%/99%)或 MAD(k*MAD)。NaN 保留 NaN。"""
    obs = s.dropna()
    if len(obs) < 3:
        return s.copy()
    method = str(cfg.get("method", "quantile")).lower()
    if method == "quantile":
        lo = obs.quantile(cfg.get("lower", 0.01))
        hi = obs.quantile(cfg.get("upper", 0.99))
        return s.clip(lower=lo, upper=hi)
    if method == "mad":
        med = obs.median()
        mad = float((obs - med).abs().median())
        k = float(cfg.get("mad_k", 3.0))
        if mad <= 0:
            return s.copy()
        bound = k * 1.4826 * mad
        return s.clip(lower=med - bound, upper=med + bound)
    raise ValueError(f"unknown winsorize method: {method}")


def _design_matrix(
    log_mcap: pd.Series, sectors: pd.Series, use_sector: bool
) -> np.ndarray:
    cols = [np.asarray(log_mcap, dtype=float)]
    if use_sector and sectors is not None:
        dummies = pd.get_dummies(
            sectors.astype("category"), drop_first=True, dtype=float
        )
        if dummies.shape[1] > 0:
            dummies.index = log_mcap.index
            cols.append(dummies.to_numpy())
    X = np.column_stack(cols)
    return np.column_stack([np.ones(len(X)), X])  # intercept


def neutralize_cross_section(
    y: pd.Series,
    log_mcap: pd.Series,
    sectors: pd.Series | None,
    cfg: dict,
) -> tuple[pd.Series, dict]:
    """截面回归取残差：y ~ 1 + log_mcap [+ 板块哑变量]。

    返回 (残差 Series, 诊断 dict)。哑变量列共线时加岭兜底
    ``neutralization.ridge_floor``；完全失败时回退仅市值，再失败返回原值。
    """
    diag: dict = {"mode": "sector", "ok": True}
    n = len(y)
    use_sector = n >= int(cfg.get("min_symbols_for_sector", 80))
    diag["mode"] = "sector" if use_sector else "mcap_only"
    if not use_sector:
        diag["note"] = (
            f"cross-section {n} < min_symbols_for_sector; mcap-only neutralization"
        )
    if log_mcap is None or log_mcap.dropna().empty:
        # 无 PIT 市值（公开数据基线）：size 中性化不可做。
        # 若仍有可信板块历史，则降级为 sector-only 去均值（含截距）；
        # 连板块也没有时明确跳过，只保留 zscore + 截距，绝不伪造暴露。
        has_sector = (
            sectors is not None
            and len(sectors) == n
            and sectors.reindex(y.index).notna().any()
            and sectors.reindex(y.index).nunique(dropna=True) > 1
        )
        if has_sector:
            dummies = pd.get_dummies(
                sectors.reindex(y.index).astype("category"),
                drop_first=True,
                dtype=float,
            )
            if dummies.shape[1] > 0:
                X = np.column_stack([np.ones(n), dummies.to_numpy()])
                Y = np.asarray(y, dtype=float)
                beta, *_ = np.linalg.lstsq(X, Y, rcond=None)
                resid = Y - X @ beta
                diag.update(
                    mode="sector_only",
                    degraded="no_market_cap",
                    note="no mcap data; sector-only neutralization with intercept",
                )
                return pd.Series(resid, index=y.index, dtype=float), diag
        diag.update(
            ok=False,
            mode="none",
            degraded="no_market_cap",
            note="no mcap/sector data; neutralization skipped (zscore + intercept only)",
        )
        return y.copy(), diag
    lm = log_mcap.reindex(y.index)
    if lm.isna().any():
        lm = lm.fillna(lm.mean())
    X = _design_matrix(lm, sectors, use_sector)
    Y = np.asarray(y, dtype=float)
    beta, *_ = np.linalg.lstsq(X, Y, rcond=None)
    resid = Y - X @ beta
    if not np.all(np.isfinite(resid)) or np.nanstd(resid) <= 0:
        floor = float(cfg.get("ridge_floor", 1e-8))
        A = X.T @ X + floor * np.eye(X.shape[1])
        beta = np.linalg.solve(A, X.T @ Y)
        resid = Y - X @ beta
        diag["ridge_fallback"] = True
    out = pd.Series(resid, index=y.index, dtype=float)
    return out, diag


def zscore_cross_section(s: pd.Series, cfg: dict) -> pd.Series:
    """截面标准化：zscore 或排名正态化（rank -> 正态分位数）。"""
    method = str(cfg.get("method", "zscore")).lower()
    obs = s.dropna()
    if len(obs) < 2:
        return s.copy()
    if method == "zscore":
        sd = obs.std(ddof=0)
        # 零方差（常数截面）→ 观察值全为 0（均值即自身），NaN 保留
        if sd is None or sd <= 0 or not np.isfinite(sd):
            return pd.Series(
                np.where(s.notna(), 0.0, np.nan), index=s.index, dtype=float
            )
        return (s - obs.mean()) / sd
    if method == "rank_norm":
        from scipy.stats import norm

        ranks = s.rank(method="average", pct=True)
        # 避免无穷分位：把 (0,1) 夹到 (eps, 1-eps)
        ranks = ranks.clip(1e-4, 1 - 1e-4)
        return pd.Series(norm.ppf(ranks.to_numpy()), index=s.index, dtype=float)
    raise ValueError(f"unknown standardize method: {method}")


def preprocess_factors(
    factors: dict[str, pd.DataFrame],
    loader,
    config: dict,
) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """按日 PIT 币池预处理全部因子。

    返回 ``(z_dict, coverage_dict)``：
    - z_dict[name]：宽表 index=date, columns=symbol 的标准化值；
    - coverage_dict[name]：同形状布尔表，True 表示「原始值可观察（填零之前）」。

    诊断：函数同时把逐日诊断写入返回 dict 之外的
    ``preprocess_factors.last_diagnostics``（模块级属性，供测试/报告读取），
    包含每日币池数、降级模式与豁免命中情况。
    """
    cfg = _sub(config)
    # 方向：registry 注册方向为默认，配置 preprocess.directions 显式覆盖
    directions = {**_registry_directions(), **(cfg.get("directions", {}) or {})}
    exempt = list(cfg.get("neutralization", {}).get("exempt_factors", ["log_mcap"]))
    min_cs = int(cfg.get("universe", {}).get("min_cross_section", 10))
    fill = float(cfg.get("missing", {}).get("fill", 0.0))

    all_dates = sorted(
        {d for df in factors.values() if df is not None for d in df.index}
    )
    z_out: dict[str, pd.DataFrame] = {}
    cov_out: dict[str, pd.DataFrame] = {}
    diagnostics: dict[str, dict] = {}

    market_cache: dict[pd.Timestamp, pd.DataFrame] = {}

    names = [n for n, df in factors.items() if df is not None and len(df)]
    for name in names:
        z_out[name] = pd.DataFrame(index=pd.DatetimeIndex(all_dates))
        cov_out[name] = pd.DataFrame(index=pd.DatetimeIndex(all_dates))

    for date in all_dates:
        ts = pd.Timestamp(date)
        # 当日币池：PIT get_universe（排除稳定币/包装币/上市<90天等）
        universe, _audit = _universe_symbols(loader, ts, config)
        universe = list(universe)
        day_diag: dict = {"date": str(ts), "n_universe": len(universe)}
        if len(universe) < min_cs:
            day_diag["skip"] = f"universe {len(universe)} < min_cross_section {min_cs}"
            diagnostics[str(ts)] = day_diag
            continue
        if ts not in market_cache:
            market_cache[ts] = _daily_market(loader, ts)
        mk = market_cache[ts].reindex(universe)
        if len(universe) < min_cs:
            day_diag["skip"] = f"universe {len(universe)} < min_cross_section {min_cs}"
            diagnostics[str(ts)] = day_diag
            continue
        log_mcap = np.log(mk["circ_mcap"].astype(float).clip(lower=1e-9))
        sectors = mk["sector"] if "sector" in mk.columns else None
        for name in names:
            df = factors[name]
            row = df.loc[ts] if ts in df.index else pd.Series(dtype=float)
            raw = row.reindex(universe).astype(float)
            cov = raw.notna()
            w = winsorize_cross_section(raw, cfg["winsorize"])
            w = w.fillna(fill)
            if cfg["neutralization"]["enabled"] and name not in exempt:
                neu, ndiag = neutralize_cross_section(
                    w, log_mcap, sectors, cfg["neutralization"]
                )
                day_diag.setdefault("neutralization", {})[name] = ndiag
            else:
                neu = w
                if name in exempt:
                    day_diag.setdefault("neutralization", {})[name] = {
                        "mode": "exempt",
                        "note": "自中性化豁免（如 log_mcap 作为风险因子）",
                    }
            z = zscore_cross_section(neu, cfg["standardize"])
            direction = int(directions.get(name, 1))
            if direction == -1:
                z = -z
            z_out[name].loc[ts, universe] = z.to_numpy()
            cov_out[name].loc[ts, universe] = cov.to_numpy()
        diagnostics[str(ts)] = day_diag

    for name in names:
        z_out[name] = z_out[name].sort_index().astype(float)
        cov_out[name] = cov_out[name].sort_index()
    preprocess_factors.last_diagnostics = diagnostics  # type: ignore[attr-defined]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
    return z_out, cov_out


preprocess_factors.last_diagnostics = {}  # type: ignore[attr-defined]
