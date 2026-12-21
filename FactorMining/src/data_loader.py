"""数据加载、标的池构建，以及用于冒烟测试的合成数据生成器。

数据格式：data/panel/{field}.parquet，宽表（index=DatetimeIndex，columns=币种）。
字段：open high low close volume quote_volume funding_rate open_interest
      long_short_ratio taker_buy_ratio（close 必需，其余缺失则自动忽略）
"""

import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .contract_events import contract_events, restrict_signals

ALL_FIELDS = [
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "funding_rate",
    "open_interest",
    "long_short_ratio",
    "taker_buy_ratio",
]

PILOT_FIELDS = [
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "taker_buy_ratio",
    "funding_rate",
]


class _PilotPanel(dict):
    """键仍只有允许的信号字段，额外成交证据仅供回测确定可执行性。"""

    def __init__(self, fields: dict, confirmed_trades: pd.DataFrame):
        super().__init__(fields)
        self.confirmed_trades = confirmed_trades


def _period(cfg: dict, include_test: bool) -> tuple[pd.Timestamp, pd.Timestamp]:
    """先检查研究分段，再向 Parquet 下推边界。"""
    splits = cfg["splits"]
    train, valid, test = (
        tuple(map(pd.Timestamp, splits[key])) for key in ("train", "valid", "test")
    )
    start = pd.Timestamp(cfg["data"].get("warmup_start", train[0]))
    if not start <= train[0] <= train[1] < valid[0] <= valid[1] < test[0] <= test[1]:
        raise ValueError("预热、训练、验证和测试日期须按顺序排列且不可重叠")
    if include_test and cfg.get("research_only"):
        raise ValueError("研究样例禁止加载测试集")
    return start, test[1] if include_test else valid[1]


def _check_pilot(d: Path, manifest: dict, start, end) -> None:
    """只核对截止验证日的试点文件，绝不为计算哈希扫描其他行情。"""
    if (
        manifest.get("kind") != "crypto_pilot"
        or manifest.get("research_only") is not True
        or manifest.get("fields") != PILOT_FIELDS
        or manifest.get("start") != start.date().isoformat()
        or manifest.get("end") != end.date().isoformat()
    ):
        raise ValueError("研究样例清单缺失或与分段、字段不符，请核对 manifest.json")
    files = [f"{field}.parquet" for field in PILOT_FIELDS]
    for name in [*files, "funding_events.parquet", "quality.json"]:
        path = d / name
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"研究样例缺少本地文件 {name}")
        with path.open("rb") as src:
            digest = hashlib.file_digest(src, "sha256").hexdigest()
        if digest != manifest.get("sha256", {}).get(name):
            raise ValueError(f"{name} SHA-256 与研究样例清单不符")


def load_panel(cfg: dict, root: Path, include_test: bool = False) -> dict:
    d = root / cfg["data"]["dir"]
    start, end = _period(cfg, include_test)
    path = d / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if include_test and manifest.get("research_only"):
        raise ValueError("研究样例禁止加载测试集")
    pilot = "crypto_pilot" in (cfg["data"].get("kind"), manifest.get("kind"))
    if pilot:
        contract_events(cfg, manifest.get("symbols", []), pilot=True)
        _check_pilot(d, manifest, start, end)
    data = {}
    for f in PILOT_FIELDS if pilot else ALL_FIELDS:
        p = d / f"{f}.parquet"
        if p.exists():
            metadata = pq.read_schema(p).metadata or {}
            pandas_meta = json.loads(metadata.get(b"pandas", b"{}"))
            index_columns = pandas_meta.get("index_columns", [])
            if len(index_columns) != 1 or not isinstance(index_columns[0], str):
                raise ValueError(
                    f"{p} 必须有一个持久化的时间索引，才能在读取前隔离测试集"
                )
            index_col = index_columns[0]
            data[f] = pd.read_parquet(
                p, filters=[(index_col, ">=", start), (index_col, "<=", end)]
            ).sort_index()
            frame = data[f]
            if (
                not isinstance(frame.index, pd.DatetimeIndex)
                or not frame.index.is_unique
                or frame.index.hasnans
                or not frame.columns.is_unique
                or not frame.index.to_series().between(start, end).all()
            ):
                raise ValueError(f"{p} 时间或币种索引无效，检查重复、时区及分段")
    if "close" not in data:
        raise FileNotFoundError(
            f"{d}/close.parquet 不存在。真实数据请按格式放入；"
            f"冒烟测试可运行: python -m src.data_loader --synthetic"
        )
    if cfg["data"].get("require_funding") and "funding_rate" not in data:
        raise ValueError("该研究协议要求 funding_rate.parquet")
    idx, cols = data["close"].index, data["close"].columns
    if idx.empty or cols.empty:
        raise ValueError("分段内没有可用行情")
    if pilot:
        expected = pd.date_range(start, end, freq="D")
        if any(
            not v.index.equals(expected) or list(v.columns) != manifest["symbols"]
            for v in data.values()
        ):
            raise ValueError("研究面板并未覆盖冻结币种或完整 UTC 日历")
        # 价格有效且原档成交笔数为正，但量额不一致的日期仍可给已有头寸估值。
        # 交易证据取自已核验的质量记录，未知数据不能误当作成交确认。
        quality = json.loads((d / "quality.json").read_text(encoding="utf-8"))
        confirmed = pd.DataFrame(False, index=idx, columns=cols)
        for issue in quality["issues"]:
            if issue["reason"] != "invalid_turnover":
                continue
            day, symbol = pd.Timestamp(issue["date"]), issue["symbol"]
            if (
                day not in idx
                or symbol not in cols
                or issue["trade_count"] <= 0
                or issue["volume"] <= 0
                or issue["quote_volume"] <= 0
                or not pd.isna(data["volume"].at[day, symbol])
                or not pd.isna(data["quote_volume"].at[day, symbol])
            ):
                raise ValueError("异常成交量对应的原档证据不一致")
            confirmed.at[day, symbol] = True
        return _PilotPanel(data, confirmed)
    elif cfg["data"].get("freq") == "1d":
        # 整行缺报仍占一日，不能因跳过空行而缩短实际持有期。
        idx = pd.date_range(idx.min(), idx.max(), freq="D", name=idx.name)
    return {k: v.reindex(index=idx, columns=cols) for k, v in data.items()}


def build_universe(data: dict, cfg: dict) -> pd.DataFrame:
    """标的池：上线满 min_listing_days 且滚动成交额排名前 N。只用 t 及以前的数据。"""
    d = cfg["data"]
    close = data["close"]
    if "quote_volume" not in data and "volume" not in data:
        raise ValueError(
            "缺少 quote_volume.parquet 或 volume.parquet，无法构建流动性标的池"
        )
    qv = data["quote_volume"] if "quote_volume" in data else close * data["volume"]
    valid = close.gt(0) & np.isfinite(close) & qv.gt(0) & np.isfinite(qv)
    if "volume" in data:
        valid &= data["volume"].gt(0) & np.isfinite(data["volume"])
    if "funding_rate" in data:
        valid &= np.isfinite(data["funding_rate"])
    elif d.get("require_funding"):
        raise ValueError("该研究协议要求资金费率")
    history = max(1, d["min_listing_days"])
    listed = valid.rolling(history).sum().eq(history)
    if "splits" in cfg:
        listed.loc[listed.index < pd.Timestamp(cfg["splits"]["train"][0])] = False
    restrict_signals(listed, cfg)
    window = d["liquidity_window"]
    liq = (
        qv.where(valid)
        .rolling(window, min_periods=min(10, window))
        .mean()
        .where(listed)
    )
    rank = liq.rank(axis=1, ascending=False, method="first")
    return (rank <= d["universe_top_n"]) & listed


def restrict(data: dict, universe: pd.DataFrame, cfg: dict, include_test: bool):
    """公式可用预热历史，预热行不进标的池或评分，迭代不可读测试集。"""
    start, end = _period(cfg, include_test)
    fields = {k: v.loc[start:end] for k, v in data.items()}
    if isinstance(data, _PilotPanel):
        fields = _PilotPanel(fields, data.confirmed_trades.loc[start:end])
    return fields, universe.loc[start:end]


# ---------------- 合成数据（仅用于验证流程，不代表真实市场）----------------
def make_synthetic(
    out_dir: Path, n_symbols=60, start="2019-01-01", periods=2370, seed=7
):
    out_dir = Path(out_dir)
    marker = out_dir / "manifest.json"
    existing = list(out_dir.glob("*.parquet"))
    if marker.exists() or existing or marker.is_symlink():
        refusal = f"{out_dir} 已有真实或未知数据，拒绝写入合成行情"
        if not marker.is_file() or marker.is_symlink():
            raise FileExistsError(refusal)
        try:
            old = json.loads(marker.read_text(encoding="utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise FileExistsError(refusal) from exc
        if (
            not isinstance(old, dict)
            or old.get("kind") != "synthetic"
            or old.get("research_only") is not True
            or any(p.is_symlink() or p.stem not in ALL_FIELDS for p in existing)
        ):
            raise FileExistsError(refusal)
    rng = np.random.default_rng(seed)
    T, n = periods, n_symbols
    idx = pd.date_range(start, periods=T, freq="D")
    cols = [f"COIN{i:03d}" for i in range(n)]
    vol_i = rng.uniform(0.02, 0.06, n)
    mkt = rng.normal(0, 0.02, (T, 1))
    idio = rng.normal(0, 1, (T, n)) * vol_i

    mu = rng.normal(0.0002, 0.0003, n)
    fund = np.zeros((T, n))
    for t in range(1, T):
        fund[t] = 0.9 * fund[t - 1] + 0.1 * mu + rng.normal(0, 0.0002, n)

    ret = np.zeros((T, n))
    for t in range(T):
        r = mkt[t] + idio[t]
        if t >= 1:
            z = (fund[t - 1] - fund[t - 1].mean()) / (fund[t - 1].std() + 1e-12)
            r = r - 0.0015 * z  # 植入信号：高资金费率 → 低未来收益
        if t >= 2:
            r = r - 0.06 * ret[t - 2]  # 植入信号：滞后 2 期的短期反转
        ret[t] = r
    close = pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=idx, columns=cols)

    open_ = close.shift(1).fillna(close)
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.01, (T, n))))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.01, (T, n))))
    base_v = np.exp(rng.normal(12, 1.2, n))
    volume = pd.DataFrame(
        base_v * np.exp(rng.normal(0, 0.3, (T, n))), index=idx, columns=cols
    )
    panels = {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "quote_volume": volume * close,
        "funding_rate": pd.DataFrame(fund, index=idx, columns=cols),
        "open_interest": pd.DataFrame(
            1e6 * np.exp(np.cumsum(rng.normal(0, 0.02, (T, n)), axis=0)),
            index=idx,
            columns=cols,
        ),
        "long_short_ratio": pd.DataFrame(
            rng.normal(1, 0.2, (T, n)), index=idx, columns=cols
        ),
        "taker_buy_ratio": pd.DataFrame(
            np.clip(0.5 + 0.05 * rng.normal(0, 1, (T, n)), 0, 1),
            index=idx,
            columns=cols,
        ),
    }
    for i in range(max(1, n - 10), n):  # 最后至多 10 个币晚上线，模拟新币
        off = int(rng.integers(100, 800))
        for p in panels.values():
            p.iloc[:off, i] = np.nan
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "kind": "synthetic",
        "research_only": True,
        "seed": seed,
        "start": str(idx[0].date()),
        "end": str(idx[-1].date()),
        "symbols": cols,
        "fields": list(panels),
    }
    # 先标记来源，写盘中断也不得被误当作正式数据。
    marker.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for k, v in panels.items():
        v.to_parquet(out_dir / f"{k}.parquet")
    print(f"合成数据已写入 {out_dir}（{T} 天 × {n} 币）")


if __name__ == "__main__":
    import yaml

    ap = argparse.ArgumentParser()
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    root = Path(__file__).resolve().parent.parent
    cfg = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
    if a.synthetic:
        make_synthetic(root / cfg["data"]["dir"])
