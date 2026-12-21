"""Basic performance statistics; default frequency is hourly bars."""
import numpy as np
def summarize(net_returns, periods_per_year=24*365):
    r = np.asarray(net_returns, dtype=float)
    if not np.isfinite(periods_per_year) or periods_per_year <= 0:
        raise ValueError("periods_per_year must be finite and positive")
    if not np.isfinite(r).all():
        raise ValueError("net returns must be finite; missing observations cannot be dropped")
    if not len(r):
        return {"observations": 0}
    equity = np.cumprod(1+r)
    peak = np.maximum.accumulate(np.concatenate(([1.0], equity)))[1:]
    dd = equity/peak-1
    vol = float(np.std(r, ddof=1)) if len(r)>1 else 0.0
    downside = float(np.sqrt(np.mean(np.minimum(r, 0.0) ** 2)))
    gains = float(r[r > 0].sum())
    losses = float(-r[r < 0].sum())
    total_return = float(equity[-1]-1)
    if total_return > -1:
        annualized_return = float((1+total_return) ** (periods_per_year/len(r)) - 1)
    else:
        annualized_return = -1.0
    return {
        "observations": int(len(r)),
        "total_return": total_return,
        "annualized_return": annualized_return,
        "annualized_sharpe": float(np.mean(r)/vol*np.sqrt(periods_per_year)) if vol>0 else 0.0,
        "annualized_sortino": float(np.mean(r)/downside*np.sqrt(periods_per_year)) if downside>0 else None,
        "annualized_volatility": float(vol*np.sqrt(periods_per_year)),
        "max_drawdown": float(np.min(dd)),
        "calmar_ratio": float(annualized_return / -np.min(dd)) if np.min(dd)<0 else None,
        "profit_factor_per_bar": gains / losses if losses > 0 else None,
        "worst_bar_return": float(np.min(r)),
        "best_bar_return": float(np.max(r)),
        "win_rate": float(np.mean(r>0)),
    }
