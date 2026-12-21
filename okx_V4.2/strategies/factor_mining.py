"""Exploratory OKX factor IC report; NOT an out-of-sample validation."""
import argparse
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from backtest.data_loader import clean_ohlcv_frame
from backtest.okx_market_data import OkxMarketDataClient, _to_ms
from strategies.alpha_factors import (
    FACTOR_COLS,
    build_factors,
    execution_aligned_forward_return,
)


def bar_interval_ms(bar):
    text = str(bar).strip()
    units = {"m": 60_000, "H": 3_600_000, "D": 86_400_000}
    unit = text[-1:]
    amount = text[:-1]
    if unit not in units or not amount.isdigit() or int(amount) <= 0:
        raise ValueError(f"unsupported bar interval: {bar!r}")
    return int(amount) * units[unit]


def fetch_history(inst, bar="1H", days=125, client=None, end=None):
    """Fetch completed, validated candles for a recent time window."""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise ValueError("days must be a positive integer")
    interval_ms = bar_interval_ms(bar)
    end_ms = (int(datetime.now(timezone.utc).timestamp() * 1000)
              if end is None else _to_ms(end, "end"))
    start_ms = end_ms - days * 86_400_000
    client = client or OkxMarketDataClient()
    frame = client.fetch_history_candles(
        inst, bar, start=start_ms, end=end_ms,
    )
    return clean_ohlcv_frame(
        frame, expected_interval_ms=interval_ms, require_contiguous=True,
    )


def report(df, horizon=6, expected_interval_ms=3_600_000):
    x = build_factors(df, expected_interval_ms=expected_interval_ms)
    fwd = execution_aligned_forward_return(x.open, horizon)
    out = []
    for col in FACTOR_COLS:
        pair = pd.concat([x[col], fwd], axis=1).dropna()
        ic = pair.iloc[:, 0].rank().corr(pair.iloc[:, 1].rank()) if len(pair) > 30 else np.nan
        out.append({"factor": col, "spearman_ic": ic, "observations": len(pair)})
    return pd.DataFrame(out).sort_values("spearman_ic", ascending=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inst", default="BTC-USDT-SWAP")
    parser.add_argument("--bar", default="1H")
    parser.add_argument("--days", type=int, default=125)
    parser.add_argument("--horizon", type=int, default=6)
    args = parser.parse_args(argv)
    interval_ms = bar_interval_ms(args.bar)
    data = fetch_history(args.inst, bar=args.bar, days=args.days)
    print("bars:", len(data))
    print(report(data, args.horizon, expected_interval_ms=interval_ms).to_string(index=False))
    print("Volume is OKX vol (contracts for swaps).")
    print("WARNING: exploratory in-sample IC only; not evidence of tradable alpha.")


if __name__ == "__main__":
    main()
