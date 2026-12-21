"""Normalize, validate, load, and align timestamped OHLCV data."""
from collections.abc import Mapping

import numpy as np
import pandas as pd

REQUIRED = ["ts", "open", "high", "low", "close", "volume"]
PREPARED_FEATURES = [
    "open_rel_prev_close", "high_rel_prev_close", "low_rel_prev_close",
    "close_rel_prev_close", "log_volume_change",
]


def _timestamps_to_ms(values):
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.notna().all():
        result = numeric.to_numpy(dtype=float)
    else:
        parsed = pd.to_datetime(values, errors="coerce", utc=True)
        if parsed.isna().any():
            raise ValueError("ts must contain valid millisecond or UTC-parseable timestamps")
        # Pin the unit explicitly: pandas 3 may parse at microsecond precision,
        # so treating its raw int64 values as nanoseconds silently shifts time.
        values_ns = parsed.dt.as_unit("ns").astype("int64").to_numpy(dtype="int64")
        if (values_ns % 1_000_000 != 0).any():
            raise ValueError("ts must have millisecond precision")
        result = values_ns // 1_000_000
    if not np.isfinite(result).all() or not np.equal(result, np.floor(result)).all():
        raise ValueError("ts must contain finite integer millisecond timestamps")
    return result.astype("int64")


def clean_ohlcv_frame(frame, expected_interval_ms=None, require_contiguous=False,
                      extra_numeric_columns=None):
    """Return validated, timestamp-sorted OHLCV; never synthesize missing bars.

    If a `confirm` column is present, only exchange-confirmed candles (`1`) are
    retained. Duplicate timestamps and gaps are errors rather than silently
    filled or forward-filled. Time windows use [start, end) semantics upstream.
    """
    if not isinstance(frame, pd.DataFrame):
        raise TypeError("frame must be a pandas DataFrame")
    missing = set(REQUIRED).difference(frame.columns)
    if missing:
        raise ValueError(f"Missing columns: {sorted(missing)}")
    extra_numeric_columns = list(extra_numeric_columns or [])
    if set(extra_numeric_columns).intersection(REQUIRED):
        raise ValueError("extra numeric columns must not replace required OHLCV columns")
    missing_extra = set(extra_numeric_columns).difference(frame.columns)
    if missing_extra:
        raise ValueError(f"Missing requested columns: {sorted(missing_extra)}")
    if expected_interval_ms is not None and (
        not isinstance(expected_interval_ms, (int, np.integer))
        or isinstance(expected_interval_ms, (bool, np.bool_))
        or expected_interval_ms <= 0
    ):
        raise ValueError("expected_interval_ms must be a positive integer")
    if require_contiguous and expected_interval_ms is None:
        raise ValueError("require_contiguous requires expected_interval_ms")

    df = frame.copy()
    df["ts"] = _timestamps_to_ms(df["ts"])
    if "confirm" in df.columns:
        confirm = df["confirm"].astype(str)
        if not confirm.isin({"0", "1"}).all():
            raise ValueError("confirm must contain only '0' or '1'")
        df = df.loc[confirm.eq("1")].copy()
    if df.empty:
        raise ValueError("no confirmed OHLCV rows remain")
    if df["ts"].duplicated().any():
        raise ValueError("Duplicate timestamps are not allowed")
    df = df.sort_values("ts", kind="mergesort").reset_index(drop=True)

    required_numeric_columns = [c for c in REQUIRED if c != "ts"]
    for col in required_numeric_columns + extra_numeric_columns:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    required_values = df[required_numeric_columns].to_numpy(dtype=float)
    if df[required_numeric_columns].isna().any().any() or not np.isfinite(required_values).all():
        raise ValueError("required OHLCV columns must be complete and finite")
    for col in extra_numeric_columns:
        values = df[col].to_numpy(dtype=float)
        if df[col].isna().any() or not np.isfinite(values).all():
            raise ValueError(
                f"{col} must be numeric and complete; use 0 outside funding settlement intervals"
            )
    prices = df[["open", "high", "low", "close"]]
    if (prices <= 0).any().any() or (df["volume"] < 0).any():
        raise ValueError("prices must be positive and volume non-negative")
    if (df["high"] < prices[["open", "close"]].max(axis=1)).any():
        raise ValueError("high must be at least max(open, close)")
    if (df["low"] > prices[["open", "close"]].min(axis=1)).any():
        raise ValueError("low must be at most min(open, close)")
    if (df["high"] < df["low"]).any():
        raise ValueError("high must be at least low")
    if expected_interval_ms is not None and len(df) > 1:
        deltas = np.diff(df["ts"].to_numpy(dtype="int64"))
        if require_contiguous and not np.all(deltas == expected_interval_ms):
            mismatch = int(np.flatnonzero(deltas != expected_interval_ms)[0])
            left = int(df["ts"].iloc[mismatch])
            right = int(df["ts"].iloc[mismatch + 1])
            missing = max(0, int(deltas[mismatch] // expected_interval_ms) - 1)
            raise ValueError(
                f"timestamp gaps/interval mismatch after {left} before {right} "
                f"(expected {expected_interval_ms} ms; approximately {missing} bars missing)"
            )
        if not require_contiguous and (deltas <= 0).any():
            raise ValueError("timestamps must be strictly increasing")
    return df.reset_index(drop=True)


def load_ohlcv_csv(path, extra_numeric_columns=None, expected_interval_ms=None,
                   require_contiguous=False):
    df = pd.read_csv(path)
    return clean_ohlcv_frame(
        df, expected_interval_ms=expected_interval_ms,
        require_contiguous=require_contiguous,
        extra_numeric_columns=extra_numeric_columns,
    )


def align_ohlcv_frames(frames: Mapping, expected_interval_ms):
    """Align clean instruments on their exact common timestamps without fills.

    Every input series must itself be continuous. The returned long-form panel
    contains only the common time intersection, sorted by `ts, instId`.
    """
    if not isinstance(frames, Mapping) or not frames:
        raise ValueError("frames must be a non-empty instrument-to-DataFrame mapping")
    cleaned = {}
    common = None
    for inst_id, frame in frames.items():
        name = str(inst_id).strip()
        if not name or name in cleaned:
            raise ValueError("instrument IDs must be unique non-empty strings")
        bars = clean_ohlcv_frame(
            frame, expected_interval_ms=expected_interval_ms, require_contiguous=True,
        )
        timestamps = set(bars["ts"].tolist())
        common = timestamps if common is None else common.intersection(timestamps)
        cleaned[name] = bars
    common_ts = sorted(common or ())
    if not common_ts:
        raise ValueError("instruments have no common timestamps")

    rows = []
    for inst_id, bars in cleaned.items():
        aligned = bars.loc[bars["ts"].isin(common_ts), REQUIRED].copy()
        if aligned["ts"].tolist() != common_ts:
            raise ValueError(f"{inst_id} is missing timestamps in the common interval")
        aligned.insert(1, "instId", inst_id)
        rows.append(aligned)
    return pd.concat(rows, ignore_index=True).sort_values(
        ["ts", "instId"], kind="mergesort",
    ).reset_index(drop=True)


def prepare_research_panel(aligned_panel, expected_interval_ms):
    """将已对齐 OHLCV 转为保留原价的因果研究面板。

    相对价格以本标的上一根收盘为分母，成交量特征为 log1p(volume)
    的一阶差分。仅删除共同首根的预热缺失，不填补行情缺口。
    """
    if not isinstance(aligned_panel, pd.DataFrame):
        raise TypeError("aligned_panel must be a DataFrame")
    missing = {"instId", *REQUIRED}.difference(aligned_panel.columns)
    if missing:
        raise ValueError(f"aligned_panel is missing columns: {sorted(missing)}")
    if aligned_panel.empty or aligned_panel["instId"].isna().any():
        raise ValueError("aligned_panel must contain complete instruments")
    if aligned_panel.duplicated(["ts", "instId"]).any():
        raise ValueError("duplicate instrument timestamps are not allowed")
    groups = {
        inst_id: group[REQUIRED]
        for inst_id, group in aligned_panel.groupby("instId", sort=True)
    }
    panel = align_ohlcv_frames(groups, expected_interval_ms)
    timestamps = panel["ts"].unique()
    if len(timestamps) < 2:
        raise ValueError("at least two aligned candles are required for normalization")
    if len(panel) != len(aligned_panel):
        raise ValueError("aligned_panel contains incomplete instrument timestamps")

    normalized = []
    for _, group in panel.groupby("instId", sort=True):
        values = group.copy()
        previous_close = values["close"].shift(1)
        for field in ("open", "high", "low", "close"):
            values[f"{field}_rel_prev_close"] = values[field] / previous_close - 1.0
        values["log_volume_change"] = np.log1p(values["volume"]).diff()
        normalized.append(values)
    result = pd.concat(normalized, ignore_index=True)
    result = result.dropna(subset=PREPARED_FEATURES).sort_values(
        ["ts", "instId"], kind="mergesort",
    ).reset_index(drop=True)
    if (len(result) != (len(timestamps) - 1) * len(groups)
            or not np.isfinite(result[PREPARED_FEATURES].to_numpy(dtype=float)).all()):
        raise ValueError("prepared panel must be complete and finite")
    return result


def align_funding_events_to_bars(bars, funding, rate_column="realizedRate",
                                 output_column="funding_rate"):
    """Map realized settlement events to matching bar opens for backtests.

    Rates are zero only between the first and last supplied settlement events;
    bars outside that observed interval remain NaN, so a caller must trim to
    covered bars before passing the result to the backtest engine. Events at a
    time later than the last bar remain unapplied (for example, a settlement at
    00:00 while the 23:00 candle is still forming).
    A settlement at time T maps to the bar whose open is T; the backtest engine
    then charges that rate on the position held at that open, matching OKX's
    settlement-time accounting.
    """
    if not isinstance(funding, pd.DataFrame):
        raise TypeError("funding must be a pandas DataFrame")
    required = {"fundingTime", rate_column}
    missing = required.difference(funding.columns)
    if missing:
        raise ValueError(f"Missing funding columns: {sorted(missing)}")
    clean_bars = clean_ohlcv_frame(bars)
    events = funding[["fundingTime", rate_column]].copy()
    events["fundingTime"] = _timestamps_to_ms(events["fundingTime"])
    events[rate_column] = pd.to_numeric(events[rate_column], errors="coerce")
    if events[rate_column].isna().any() or not np.isfinite(events[rate_column].to_numpy(dtype=float)).all():
        raise ValueError(f"{rate_column} must contain finite numeric rates")
    if events["fundingTime"].duplicated().any():
        raise ValueError("duplicate fundingTime values are not allowed")
    events = events.sort_values("fundingTime", kind="mergesort").reset_index(drop=True)
    if events.empty:
        raise ValueError("funding must contain at least one settlement event")

    first, last = int(events.fundingTime.iloc[0]), int(events.fundingTime.iloc[-1])
    ts = clean_bars["ts"]
    result = clean_bars.copy()
    result[output_column] = np.nan
    covered = ts.between(first, last, inclusive="both")
    result.loc[covered, output_column] = 0.0
    by_ts = events.set_index("fundingTime")[rate_column]
    matching = ts.isin(by_ts.index)
    result.loc[matching, output_column] = ts.loc[matching].map(by_ts).to_numpy(dtype=float)

    # A settlement inside candle coverage must map to its exact open timestamp.
    candle_min, candle_max = int(ts.iloc[0]), int(ts.iloc[-1])
    in_candle_range = events.fundingTime.between(candle_min, candle_max, inclusive="both")
    unmatched = events.loc[in_candle_range & ~events.fundingTime.isin(ts), "fundingTime"]
    if not unmatched.empty:
        raise ValueError("funding settlement timestamp does not match an OHLCV bar open")
    return result
