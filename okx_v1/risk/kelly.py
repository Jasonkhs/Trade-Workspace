"""Constrained half-Kelly sizing from net-of-cost returns."""
import numpy as np

def half_kelly_single(net_returns, equity, max_leverage=2.0,
                      max_fraction_of_equity=0.30, min_obs=100,
                      shrink=0.50):
    """
    Approximation f*=mu/variance for arithmetic net returns per decision period.
    Uses shrinkage to reduce estimation error, then half-Kelly and hard caps.
    Returns fraction of equity as notional, not margin.
    """
    r = np.asarray(net_returns, dtype=float)
    r = r[np.isfinite(r)]
    if len(r) < min_obs:
        return {"fraction":0.0,"raw_kelly":0.0,"reason":"insufficient observations"}
    mu = float(np.mean(r))
    var = float(np.var(r, ddof=1))
    if mu <= 0 or var <= 1e-12:
        return {"fraction":0.0,"raw_kelly":0.0,"reason":"non-positive edge or unstable variance"}
    raw = mu/var
    half = 0.5 * shrink * raw
    cap = min(max_fraction_of_equity, max_leverage)
    f = float(np.clip(half, 0.0, cap))
    return {"fraction":f,"raw_kelly":raw,"mu":mu,"variance":var,"reason":"ok"}

def half_kelly_portfolio(net_return_matrix, equity, max_gross_leverage=2.0,
                         max_weight_per_asset=0.15, min_obs=150,
                         shrink=0.50):
    """
    Covariance-aware half-Kelly: w = 0.5 * shrink * inv(cov) @ mean.
    Input columns are asset net returns per same period, already after fees,
    funding and slippage. Returns signed notional fractions of equity.
    """
    x = np.asarray(net_return_matrix, dtype=float)
    if x.ndim != 2 or x.shape[0] < min_obs:
        return np.zeros(x.shape[1] if x.ndim==2 else 0), {"reason":"insufficient observations"}
    x = x[np.all(np.isfinite(x),axis=1)]
    if x.shape[0] < min_obs:
        return np.zeros(x.shape[1]), {"reason":"insufficient complete observations"}
    mu = x.mean(axis=0)
    cov = np.cov(x, rowvar=False)
    cov = np.atleast_2d(cov) + np.eye(x.shape[1])*1e-6
    try:
        raw = np.linalg.solve(cov, mu)
    except np.linalg.LinAlgError:
        return np.zeros(x.shape[1]), {"reason":"singular covariance"}
    w = 0.5 * shrink * raw
    w = np.clip(w, -max_weight_per_asset, max_weight_per_asset)
    gross = np.abs(w).sum()
    if gross > max_gross_leverage:
        w *= max_gross_leverage/gross
    # Do not create a trade when expected portfolio edge is non-positive.
    if float(w @ mu) <= 0:
        w[:] = 0
    return w, {"reason":"ok","mean_net_returns":mu.tolist(),
               "gross_notional_fraction":float(np.abs(w).sum())}
