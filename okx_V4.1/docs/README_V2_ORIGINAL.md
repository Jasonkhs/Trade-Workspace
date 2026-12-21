# OKX Multi-Factor Alpha + Half-Kelly V2 (Research / Demo only)

This is a research upgrade, not a promise of positive alpha. Do not enable unattended order execution.

## New modules
- `alpha_factors.py`: momentum, trend, short-term reversal, volatility-adjusted momentum, candle pressure proxies, volume surprise and range expansion. Uses trailing rolling normalization and lagged rolling IC weights.
- `factor_mining.py`: fetches historical 1H candles and prints exploratory Spearman IC ranking.
- `kelly.py`: single-asset half-Kelly and covariance-aware portfolio half-Kelly utilities. Inputs must be net-of-fee, slippage and funding returns.

## Factor research protocol
1. Mine candidate factors on BTC/ETH/BCH/DOGE/AAVE 1H bars.
2. Evaluate forward returns at 1h/3h/6h/12h/24h horizons.
3. Report Spearman IC, ICIR, turnover, hit rate, net PnL after actual tier fees, slippage and funding.
4. Use time-ordered train/validation/test and walk-forward folds. Purge overlapping labels and embargo at least the prediction horizon.
5. Apply multiple-testing correction / false-discovery control; reject factors whose sign is unstable across regimes or coins.
6. Freeze factor definitions and weights before out-of-sample evaluation. Never use future returns to weight current signals.

## Current factor set
- Momentum: 6h / 24h / 72h
- Trend: EMA12 / EMA48 spread
- Reversal: negative 3h return
- Risk-adjusted momentum: 24h return / 24h realized volatility
- Candle pressure proxies: close location, candle body
- Volume surprise and range expansion

OHLCV candle pressure is only a proxy; it is not order-book imbalance. Add OKX order book, trades, open interest and funding data only after point-in-time alignment and data quality checks.

## Half-Kelly sizing
For a single strategy return stream, the approximation is:
`f* = mean(net_return) / variance(net_return)`
`half_kelly = 0.5 * shrinkage * f*`

For multiple assets:
`w* = 0.5 * shrinkage * inverse(covariance) @ mean(net_returns)`

This is an estimator, not a safe leverage guarantee. Returns must be synchronized and net of all costs. Use shrinkage, covariance regularization, hard per-asset caps, portfolio gross leverage cap, and stop trading if estimated edge is non-positive or sample size is insufficient.

## Proposed account constraints (10 USDT Demo)
- Exchange leverage setting: 2x maximum, isolated margin.
- Half-Kelly is a sizing input, never permission to exceed 2x.
- Initial risk budget per trade: max 0.25% of equity (0.025 USDT) until enough out-of-sample observations exist.
- Max gross notional: 1.0x equity during validation; may be raised up to 2.0x only after robust out-of-sample evidence.
- Max per-instrument notional: 15% equity; max portfolio gross: 60% equity during validation.
- If minimum contract size, fees, slippage, or funding makes net expected value <= 0, skip.
- If minimum contract size exceeds risk cap, skip. Do not round up.
- If fewer than 150-200 independent out-of-sample observations, Kelly allocation = 0.
- A 10 USDT account may be below the minimum tradable contract size for some instruments. That is a valid no-trade outcome.

## Important limitations
The included mining report is exploratory and calculates in-sample IC. It is not a validated backtest or evidence of alpha. The new factor and Kelly modules are research components and are not wired into the previous demo order executor. Before integration, implement purged walk-forward testing, realistic trade/fee/funding simulation, exchange-native stop-loss/take-profit, fill reconciliation, restart recovery, daily loss breaker, and portfolio-level risk checks.
