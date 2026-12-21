"""因子评估：IC / 分层 / 多空净收益 / 换手 / 衰减 / 相关性。

约定：
- t 收盘出因子，t+1 收盘成交，持有 h 根 K 线（1 根延迟，防止同根 K 线成交的乐观偏差）
- 每隔 h 根取一次样（调仓点互不重叠），IC 序列近似独立
- 多空组合：最高组等权做多、最低组等权做空，每侧名义本金 1
- 净收益 = 毛收益 - 换手×(手续费+滑点) - 资金费率成本
- 价量信号以 UTC 日收盘为准，资金费以持有期间每日实际结算费率之和按单位名义本金估计
- t 先定组，未成交部分持现金；持仓缺估值或缺资金费时净收益不可评价
"""

import math

import numpy as np
import pandas as pd
from scipy import stats

from .contract_events import execution_masks


def rowwise_corr(a: pd.DataFrame, b: pd.DataFrame, min_n: int = 10) -> pd.Series:
    m = a.notna() & b.notna()
    a, b = a.where(m), b.where(m)
    n = m.sum(axis=1)
    am = a.sub(a.mean(axis=1), axis=0)
    bm = b.sub(b.mean(axis=1), axis=0)
    den = np.sqrt((am**2).sum(axis=1) * (bm**2).sum(axis=1))
    out = (am * bm).sum(axis=1) / den
    out[n < min_n] = np.nan
    return out.replace([np.inf, -np.inf], np.nan)


def rank_ic_series(f: pd.DataFrame, r: pd.DataFrame) -> pd.Series:
    m = f.notna() & r.notna()
    return rowwise_corr(f.where(m).rank(axis=1), r.where(m).rank(axis=1))


def jsonable(x):
    if isinstance(x, dict):
        return {str(k): jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [jsonable(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if (math.isnan(x) or math.isinf(x)) else round(float(x), 6)
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.bool_,)):
        return bool(x)
    return x


class Backtester:
    def __init__(self, data: dict, cfg: dict):
        self.cfg = cfg
        b = cfg["backtest"]
        self.h = b["rebalance_bars"]
        self.G = b["n_groups"]
        self.cost_rate = (b["fee_bps"] + b["slippage_bps"]) / 1e4
        self.ppy = cfg["data"]["bars_per_year"]
        close = data["close"]
        if not close.index.is_monotonic_increasing or not close.index.is_unique:
            raise ValueError("回测时间索引须严格递增")
        tradable = close.gt(0) & np.isfinite(close)
        confirmed = getattr(data, "confirmed_trades", False)
        for name in ("volume", "quote_volume"):
            if name in data:
                # 停牌日即使重复旧价格也不能成交，仅接受有原档成交证据的量额异常。
                qty = data[name]
                tradable &= (qty.gt(0) & np.isfinite(qty)) | (qty.isna() & confirmed)
        opening, tradable = execution_masks(tradable, cfg)
        self.close = close.where(tradable)
        self.index = close.index
        horizons = set(b["decay_horizons"]) | {self.h}
        if self.G < 2 or min(horizons) < 1:
            raise ValueError("分组数至少为 2，持有期必须为正")
        self.entry = close.where(opening).shift(-1)
        self.fwd = {}
        for k in horizons:
            # 整段缺报时不能跨档计算收益，避免跨上下架或改换合约。
            valid = tradable.rolling(k).sum().eq(k).shift(-(k + 1), fill_value=False)
            ret = self.close.shift(-(k + 1)) / self.entry - 1
            self.fwd[k] = ret.where(valid & np.isfinite(ret))
        fr = data.get("funding_rate")
        if fr is None and cfg["data"].get("require_funding"):
            raise ValueError("该研究协议要求资金费率，无法计算持有成本")
        self.funding = fr.where(np.isfinite(fr)) if fr is not None else None
        # t+1 日收盘入场，仅支付 t+2 至 t+1+k 的全部结算。
        self.fund = (
            {k: self.funding.rolling(k).sum().shift(-(k + 1)) for k in horizons}
            if fr is not None
            else None
        )

    def _signals(self, start, end, h):
        """仅按日历确定采样日，入场和退出均须在此分段内。"""
        return self.index[self.index.slice_indexer(start, end)][: -(h + 1) : h]

    def _first_problem(self, mask, field, *, entry=False):
        """记录第一个受影响头寸的信号日、实际问题日和币种。"""
        cells = np.argwhere(mask.to_numpy())
        if not len(cells):
            return None
        i, j = cells[0]
        date, symbol = mask.index[i], mask.columns[j]
        pos = self.index.get_loc(date)
        due = self.index[pos + 1]
        if not entry:
            path = field[symbol].iloc[pos + 2 : pos + self.h + 2]
            missing = path[path.isna()]
            due = missing.index[0] if len(missing) else path.index[-1]
        return {
            "signal_date": str(date.date()),
            "date": str(due.date()),
            "symbol": str(symbol),
        }

    @staticmethod
    def _group_weights(mask):
        return mask.div(mask.sum(axis=1).replace(0, np.nan), axis=0).fillna(0.0)

    # ---------- 核心指标 ----------
    def metrics(self, f: pd.DataFrame, start: str, end: str) -> dict:
        h, G = self.h, self.G
        signals = self._signals(start, end, h)
        f = f.reindex(index=signals, columns=self.close.columns).replace(
            [np.inf, -np.inf], np.nan
        )
        # t 已确定分组及目标权重。禁止先按未来价格、IC 可计算性或资金费筛选。
        grp = np.ceil(f.rank(axis=1, pct=True) * G).clip(1, G)
        top, bot = grp.eq(G), grp.eq(1)
        both = top.any(axis=1) & bot.any(axis=1)
        target = (self._group_weights(top) - self._group_weights(bot)).where(
            both, 0.0, axis=0
        )
        filled = self.entry.loc[signals].notna()
        w = target.where(filled, 0.0)
        ret = self.fwd[h].loc[signals]
        ic = rowwise_corr(f, ret)
        ric = rank_ic_series(f, ret)
        n = int(ric.notna().sum())
        ric_mean, ric_std = ric.mean(), ric.std()
        res = {
            "n_obs": n,
            "ic_mean": ic.mean(),
            "rank_ic_mean": ric_mean,
            "rank_ic_std": ric_std,
            "rank_icir": ric_mean / ric_std if ric_std and ric_std > 0 else np.nan,
            "rank_ic_t": ric_mean / ric_std * math.sqrt(n)
            if ric_std and ric_std > 0
            else np.nan,
            "ic_pos_ratio": (ric.dropna() > 0).mean() if n else np.nan,
        }

        gret = []
        for g in range(1, G + 1):
            group = grp.eq(g)
            weights = self._group_weights(group).where(filled, 0.0)
            # 未成交份额留现金，已成交但后续缺价则整组不可估值。
            if (weights.ne(0) & ret.isna()).any().any():
                gret.append(np.nan)
            else:
                values = weights * ret.where(weights.ne(0), 0.0)
                gret.append(values.sum(axis=1).where(group.any(axis=1)).mean())
        res["group_returns"] = gret
        res["monotonicity"] = (
            stats.spearmanr(range(1, G + 1), gret).correlation
            if not np.isnan(gret).any()
            else np.nan
        )

        unfilled = target.ne(0) & ~filled
        held = w.ne(0)
        missing_exit = held & ret.isna()
        gross = (w * ret.where(held, 0.0)).sum(axis=1, skipna=False)
        turnover = (w - w.shift(1, fill_value=0.0)).abs().sum(axis=1)
        if len(turnover):
            # 每个分段独立从空仓开始，最后一次退出也计单边手续费与滑点。
            turnover.iloc[-1] += w.iloc[-1].abs().sum()
        fund_cost = pd.Series(0.0, index=signals)
        missing_funding = pd.DataFrame(False, index=signals, columns=w.columns)
        if self.fund is not None:
            fund = self.fund[h].loc[signals]
            missing_funding = held & fund.isna()
            fund_cost = (w * fund.where(held, 0.0)).sum(axis=1, skipna=False)
        fees = turnover * self.cost_rate
        net = gross - fees - fund_cost

        bad_price, bad_funding = missing_exit.any().any(), missing_funding.any().any()
        positions = held.any().any()
        priced = positions and not (bad_price or bad_funding)
        status = "ok"
        if bad_price or bad_funding:
            status = "unpriced"
        elif not len(signals):
            status = "no_periods"
        elif unfilled.any().any():
            status = "partial_fill"
        elif not positions:
            status = "no_positions"
        res.update(
            {
                "valuation_status": status,
                "period_count": len(signals),
                "unfilled_entry_count": int(unfilled.to_numpy().sum()),
                "missing_exit_count": int(missing_exit.to_numpy().sum()),
                "missing_funding_count": int(missing_funding.to_numpy().sum()),
                "first_unfilled_entry": self._first_problem(
                    unfilled, self.close, entry=True
                ),
                "first_missing_exit": self._first_problem(missing_exit, self.close),
                "first_missing_funding": self._first_problem(
                    missing_funding, self.funding
                ),
            }
        )

        ppy = self.ppy / h

        def sharpe(s):
            return (
                s.mean() / s.std() * math.sqrt(ppy)
                if len(s) > 2 and s.std() > 0
                else np.nan
            )

        cum = (1 + net).cumprod(skipna=False)
        res.update(
            {
                "gross_ann_return": gross.mean(skipna=False) * ppy
                if positions
                else None,
                "funding_ann_cost": fund_cost.mean(skipna=False) * ppy
                if positions and self.fund is not None
                else None,
                "transaction_ann_cost": fees.mean() * ppy
                if positions and not bad_price
                else None,
                "net_ann_return": net.mean(skipna=False) * ppy if priced else None,
                "net_sharpe": sharpe(net) if priced else None,
                "max_drawdown": (cum / cum.cummax().clip(lower=1) - 1).min()
                if priced
                else None,
                "avg_turnover": turnover.mean()
                if positions and not bad_price
                else None,
            }
        )
        by_year = ric.groupby(ric.index.year).mean()
        res["rank_ic_by_year"] = by_year.to_dict()
        res["pos_year_ratio"] = (by_year > 0).mean() if len(by_year) else np.nan
        return jsonable(res)

    def ic_decay(self, f: pd.DataFrame, start: str, end: str) -> dict:
        out = {}
        for hh in self.cfg["backtest"]["decay_horizons"]:
            signals = self._signals(start, end, hh)
            ff = f.reindex(index=signals, columns=self.close.columns)
            rr = self.fwd[hh].loc[signals]
            out[str(hh)] = rank_ic_series(ff, rr).mean()
        return jsonable(out)

    @staticmethod
    def corr(a: pd.DataFrame, b: pd.DataFrame, start: str, end: str) -> float:
        a, b = a.loc[start:end], b.loc[start:end]
        m = a.notna() & b.notna()
        s = rowwise_corr(a.where(m).rank(axis=1), b.where(m).rank(axis=1))
        return float(s.mean()) if s.notna().any() else float("nan")


def composite(panels: list) -> pd.DataFrame:
    """等权合成（输入已是方向校正后的截面 z-score）。"""
    arr = np.stack([p.values for p in panels])
    cnt = np.isfinite(arr).sum(axis=0)
    s = np.nansum(np.where(np.isfinite(arr), arr, 0.0), axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        out = np.where(cnt > 0, s / cnt, np.nan)
    return pd.DataFrame(out, index=panels[0].index, columns=panels[0].columns)
