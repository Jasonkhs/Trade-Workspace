"""M02 可得时间优先的读取、特征、产品与费用版本。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from .contracts import (
    FIELDS,
    HOUR,
    PERP,
    digest,
    header,
    hour,
    instant,
    instruments,
    positive,
    stamp,
    to_contract,
)
from .risk import calculate_risk
from .store import Store, _stream


def _result(items, reasons, ids=None):
    return {
        "items": items,
        "snapshot_ids": ids or {},
        "reasons": reasons,
        "status": "NO_NEW_DECISION" if reasons else "READY",
    }


def _versions(rows, options):
    return {
        "inputs": digest(sorted(r["version_id"] for r in rows)),
        "config": digest(options),
        "engine": "m02-v5.0",
    }


def _distinct(rows, fields):
    found = set()
    for row in rows:
        key = tuple(row[f] for f in fields)
        if key in found:
            raise ValueError("AMBIGUOUS_SOURCE 同一事实存在多个来源或生命周期")
        found.add(key)


def _times(as_of, published_at, ttl_seconds):
    cutoff = instant(as_of)
    publication = instant(published_at) if published_at is not None else cutoff
    if publication < cutoff:
        raise ValueError("快照不得先于输入截止发布")
    return (
        cutoff,
        publication,
        cutoff + timedelta(seconds=positive(ttl_seconds, "ttl_seconds")),
    )


class DataEngine(Store):
    @staticmethod
    def _conflicts(conn, product, kind, as_of):
        query = """SELECT reason FROM m01_issues
                 WHERE product=? AND kind=? AND known_at<=? AND original_id IS NOT NULL"""
        return [x[0] for x in conn.execute(query, (product, kind, stamp(as_of)))]

    def _bars(
        self, conn, ids, start, end, as_of, price_type, source, *, include_revoked=False
    ):
        if price_type not in ("trade", "mark", "index") or stamp(start) >= stamp(end):
            raise ValueError("K 线价型或时段不合法")
        rows = self._visible(
            conn,
            "bar",
            ids,
            as_of,
            start=start,
            end=end,
            source=source,
            include_revoked=True,
        )
        bars = [r for r in rows if r["price_type"] == price_type]
        _distinct(bars, ("instrument_id", "open_time"))
        return (
            bars
            if include_revoked
            else [r for r in bars if r["quality_status"] == "valid"]
        )

    def get_bars(
        self, ids, timeframe, start, end, as_of, *, price_type="trade", source=None
    ):
        if timeframe != "1h":
            raise ValueError("只支持 1h")
        with self.transaction() as conn:
            return self._bars(conn, ids, start, end, as_of, price_type, source)

    def audit_bars(self, ids, start, end, as_of, *, price_type="trade"):
        """分开统计零成交、未收盘、未知时间、停牌与真实缺口。"""
        start, end = hour(start), hour(end)
        products = instruments(ids)
        with self.transaction() as conn:
            bars = self._bars(
                conn,
                products,
                start,
                end,
                as_of,
                price_type,
                None,
                include_revoked=True,
            )
        by_time = {(r["instrument_id"], r["open_time"]): r for r in bars}
        counts = {}
        issues = []
        coverage = {}
        with self.transaction() as conn:
            for ident in products:
                t = start
                valid = 0
                while t < end:
                    row = by_time.get((ident, stamp(t)))
                    if row and row["quality_status"] == "invalid":
                        state = "REVOKED"
                    elif row:
                        qty = (
                            row.get("volume_base")
                            if ident != PERP
                            else row.get("volume_contracts")
                        )
                        state = (
                            "VOLUME_UNKNOWN"
                            if qty is None
                            else "NO_TRADES"
                            if Decimal(qty) == 0
                            else "OK"
                        )
                        valid += 1
                    else:
                        versions = conn.execute(
                            """SELECT available_at,basis,eligible FROM m02_versions
                            WHERE product=? AND kind='bar' AND event_time=? AND json_extract(body,'$.price_type')=?""",
                            (ident, stamp(t), price_type),
                        ).fetchall()
                        state = "GAP"
                        if any(r["basis"] == "unknown" for r in versions):
                            state = "UNKNOWN_TIME"
                        elif any(
                            r["basis"] == "estimated" and not self.allow_estimated
                            for r in versions
                        ):
                            state = "ESTIMATE_DISABLED"
                        elif any(r["available_at"] > stamp(as_of) for r in versions):
                            state = "UNPUBLISHED"
                        elif versions:
                            state = "INCOMPLETE"
                        if state == "GAP":
                            rules = self._rules(
                                conn, [ident], "instrument_spec", t, as_of, None
                            )
                            status = rules["items"].get(ident, {}).get("status")
                            if status in ("halted", "delisted"):
                                state = status.upper()
                    counts[state] = counts.get(state, 0) + 1
                    if state != "OK":
                        issues.append(
                            {
                                "instrument_id": ident,
                                "open_time": stamp(t),
                                "state": state,
                            }
                        )
                    t += HOUR
                coverage[ident] = valid / ((end - start) / HOUR)
                issues.extend(
                    {"instrument_id": ident, "state": reason}
                    for reason in self._conflicts(conn, ident, "bar", as_of)
                )
        return {
            "counts": counts,
            "coverage": coverage,
            "issues": issues,
            "versions": [r["version_id"] for r in bars],
        }

    def _rules(self, conn, ids, kind, valid_at, known_at, tier):
        products = instruments(ids)
        rows = self._visible(conn, kind, products, known_at, include_revoked=True)
        active = stamp(valid_at)
        reasons = []
        items = {}
        for ident in products:
            candidates = [
                r
                for r in rows
                if r["instrument_id"] == ident
                and r["effective_from"] <= active
                and (r["effective_to"] is None or active < r["effective_to"])
                and (tier is None or tier == r["account_tier"])
            ]
            if self._conflicts(conn, ident, kind, known_at) or len(candidates) > 1:
                reasons.append(f"{ident}:RULE_CONFLICT")
            elif not candidates:
                reasons.append(f"{ident}:RULE_UNKNOWN")
            elif candidates[0]["quality_status"] == "invalid":
                reasons.append(f"{ident}:RULE_REVOKED")
            else:
                row = candidates[0]
                items[ident] = to_contract(row)
                if row.get("status", "trading") != "trading":
                    reasons.append(f"{ident}:{row['status'].upper()}")
        return _result(items, reasons)

    def get_instrument_specs(self, ids, valid_at, known_at):
        with self.transaction() as conn:
            return self._rules(conn, ids, "instrument_spec", valid_at, known_at, None)

    def get_fee_schedules(self, ids, valid_at, known_at, *, account_tier):
        with self.transaction() as conn:
            return self._rules(
                conn, ids, "fee_schedule", valid_at, known_at, account_tier
            )

    def universe(self, ids, valid_at, known_at):
        specs = self.get_instrument_specs(ids, valid_at, known_at)
        return [
            key for key, rule in specs["items"].items() if rule["status"] == "trading"
        ]

    def get_funding_history(self, ids, start, end, as_of):
        if list(ids) != [PERP] or stamp(start) >= stamp(end):
            raise ValueError("结算范围应为 BTC 永续的非空区间")
        with self.transaction() as conn:
            if self._conflicts(conn, PERP, "funding_settlement", as_of):
                raise ValueError("资金费来源冲突")
            rows = self._visible(
                conn,
                "funding_settlement",
                [PERP],
                as_of,
                start=start,
                end=end,
                all_revisions=True,
                include_revoked=True,
            )
        unique = {}
        for row in rows:
            if row["quality_status"] == "invalid":
                raise ValueError("资金费结算存在已撤销的修订，须独立核对")
            key = row["funding_time"]
            prior = unique.setdefault(key, row)
            if any(
                prior[k] != row[k]
                for k in (
                    "source_id",
                    "settlement_id",
                    "mark_price_at_settlement",
                    "funding_rate",
                    "funding_interval_hours",
                )
            ):
                raise ValueError("资金费包含多来源或冲突修订")
        return [
            {
                "event": to_contract(row),
                "settlement_id": row["settlement_id"],
                "raw_id": row["raw_id"],
                "source_id": row["source_id"],
                "version_id": row["version_id"],
            }
            for row in unique.values()
        ]

    def get_market_snapshot(
        self,
        ids,
        as_of,
        *,
        required_fields=("last_price", "bid_price", "ask_price", "mark_price"),
        max_age_seconds=60,
        published_at=None,
        ttl_seconds=60,
    ):
        cutoff, pub, expiry = _times(as_of, published_at, ttl_seconds)
        products = instruments(ids)
        required = list(required_fields)
        if not required or set(required) - set(FIELDS):
            raise ValueError("必需行情字段未知")
        ages = (
            max_age_seconds
            if isinstance(max_age_seconds, dict)
            else dict.fromkeys(FIELDS, max_age_seconds)
        )
        if set(required) - set(ages) or set(ages) - set(FIELDS):
            raise ValueError("字段的最大年龄未定义")
        for name, age in ages.items():
            positive(age, name)
        options = {
            "required": required,
            "age": ages,
            "products": products,
            "ttl": ttl_seconds,
        }
        items = {}
        snapshots = {}
        reasons = []
        with self.transaction(write=True) as conn:
            fields = self._visible(
                conn, "market_field", products, cutoff, include_revoked=True
            )
            _distinct(fields, ("instrument_id", "event_time", "field"))
            for ident in products:
                current = {r["field"]: r for r in fields if r["instrument_id"] == ident}
                values = dict.fromkeys(FIELDS)
                times = {}
                missing = []
                valid_until = expiry
                for name in FIELDS:
                    row = current.get(name)
                    if row is None:
                        if name in required:
                            missing.append(f"{ident}:{name}:MISSING")
                        continue
                    times[name] = row["available_at"]
                    if row["quality_status"] == "invalid":
                        if name in required:
                            missing.append(f"{ident}:{name}:REVOKED")
                        continue
                    if name in ages:
                        deadline = instant(row["event_time"]) + timedelta(
                            seconds=ages[name]
                        )
                        if deadline <= pub:
                            if name in required:
                                missing.append(f"{ident}:{name}:STALE")
                            continue
                        if name in required:
                            valid_until = min(valid_until, deadline)
                    values[name] = row["value"]
                bid, ask = values["bid_price"], values["ask_price"]
                if bid and ask and Decimal(bid) > Decimal(ask):
                    missing.append(f"{ident}:CROSSED_QUOTES")
                missing.extend(self._conflicts(conn, ident, "market_field", cutoff))
                if valid_until <= pub:
                    missing.append(f"{ident}:EXPIRED")
                rows = list(current.values())
                body = {
                    **header(
                        cutoff,
                        pub,
                        valid_until,
                        _versions(rows, options),
                        "partial" if missing else "valid",
                    ),
                    "instrument_id": ident,
                    **values,
                    "field_available_at": times,
                }
                items[ident] = body
                snapshots[ident] = self._save(
                    conn, "MarketSnapshot", body, rows, options
                )
                reasons.extend(missing)
        return _result(items, reasons, snapshots)

    def _book(self, conn, ident, cutoff, max_age_seconds):
        books = self._visible(conn, "book", [ident], cutoff)
        if not books:
            return None, "NO_CONTINUOUS_BOOK", []
        last = books[-1]
        identities = {_stream(row) for row in books}
        if len(identities) != 1:
            return None, "AMBIGUOUS_BOOK", books
        anchor = max(
            (idx for idx, row in enumerate(books) if row["action"] == "snapshot"),
            default=-1,
        )
        if anchor < 0:
            return None, "NO_BOOK_SNAPSHOT", books
        rows = books[anchor:]
        gap = conn.execute(
            """SELECT 1 FROM m01_issues WHERE stream=? AND kind='book'
                        AND known_at>=? AND known_at<=?""",
            (_stream(last), rows[0]["available_at"], stamp(cutoff)),
        ).fetchone()
        if gap:
            return None, "BOOK_GAP", rows
        if (cutoff - instant(last["event_time"])).total_seconds() >= max_age_seconds:
            return None, "BOOK_STALE", rows
        bid, ask = Decimal(last["bid_size"]), Decimal(last["ask_size"])
        if not (bid + ask):
            return None, "EMPTY_BOOK", rows
        return float((bid - ask) / (bid + ask)), "valid", rows

    def get_features(
        self,
        ids,
        feature_set,
        as_of,
        *,
        published_at=None,
        ttl_seconds=60,
        max_age_seconds=60,
    ):
        cutoff, pub, expiry = _times(as_of, published_at, ttl_seconds)
        positive(max_age_seconds, "max_age_seconds")
        products = instruments(ids)
        names = [feature_set] if isinstance(feature_set, str) else list(feature_set)
        if not names or set(names) - {"close", "return_1h", "book_imbalance"}:
            raise ValueError("未知 feature_set")
        end = cutoff.replace(minute=0, second=0, microsecond=0)
        options = {
            "features": names,
            "age": max_age_seconds,
            "products": products,
            "ttl": ttl_seconds,
        }
        items = {}
        reasons = []
        snapshots = {}
        with self.transaction(write=True) as conn:
            bars = self._bars(
                conn,
                products,
                end - 2 * HOUR,
                end,
                cutoff,
                "trade",
                None,
                include_revoked=True,
            )
            for ident in products:
                rows = []
                values = {}
                status = {}
                series = {
                    instant(b["close_time"]): b
                    for b in bars
                    if b["instrument_id"] == ident
                }
                if "close" in names or "return_1h" in names:
                    rows = list(series.values())
                    if "close" in names:
                        state = "valid" if end in series else "MISSING_CLOSE"
                        if end in series and series[end]["quality_status"] == "invalid":
                            state = "REVOKED"
                        values["close"] = (
                            series[end]["close"] if state == "valid" else None
                        )
                        status["close"] = state
                    if "return_1h" in names:
                        if any(
                            row["quality_status"] == "invalid"
                            for row in series.values()
                        ):
                            values["return_1h"] = None
                            status["return_1h"] = "REVOKED"
                        elif end in series and end - HOUR in series:
                            values["return_1h"] = float(
                                Decimal(series[end]["close"])
                                / Decimal(series[end - HOUR]["close"])
                                - 1
                            )
                            status["return_1h"] = "valid"
                        else:
                            values["return_1h"] = None
                            status["return_1h"] = "NON_ADJACENT_CLOSES"
                    if self._conflicts(conn, ident, "bar", cutoff):
                        for key in status:
                            status[key] = "BAR_CONFLICT"
                            values[key] = None
                if "book_imbalance" in names:
                    value, state, book = self._book(
                        conn, ident, cutoff, max_age_seconds
                    )
                    values["book_imbalance"] = value
                    status["book_imbalance"] = state
                    rows.extend(book)
                missing = [
                    f"{ident}:{k}:{v}" for k, v in status.items() if v != "valid"
                ]
                if pub >= expiry:
                    missing.append(f"{ident}:EXPIRED")
                versions = _versions(rows, options)
                body = {
                    **header(
                        cutoff, pub, expiry, versions, "partial" if missing else "valid"
                    ),
                    "instrument_id": ident,
                    "feature_set": names,
                    "feature_version": "close-book-v1",
                    "values": values,
                    "field_status": status,
                    "input_manifest_id": digest(versions),
                    "lookback_definition": {
                        "bar_end": stamp(end),
                        "timeframe": "1h",
                        "max_book_age_seconds": max_age_seconds,
                    },
                    "source_data_version": versions["inputs"],
                }
                items[ident] = body
                snapshots[ident] = self._save(
                    conn, "FeatureSnapshot", body, rows, options
                )
                reasons.extend(missing)
        return _result(items, reasons, snapshots)

    def get_risk_snapshot(
        self,
        ids,
        lookback,
        as_of,
        *,
        published_at=None,
        ttl_seconds=60,
        min_coverage=1.0,
        es_alpha=0.95,
        horizon="1h",
        max_age_seconds=3600,
    ):
        cutoff, pub, expiry = _times(as_of, published_at, ttl_seconds)
        positive(lookback, "lookback")
        products = instruments(ids)
        end = cutoff.replace(minute=0, second=0, microsecond=0)
        expiry = min(
            expiry,
            end + timedelta(seconds=positive(max_age_seconds, "max_age_seconds")),
        )
        options = {
            "products": products,
            "lookback": lookback,
            "min_coverage": min_coverage,
            "es_alpha": es_alpha,
            "horizon": horizon,
            "ttl": ttl_seconds,
            "age": max_age_seconds,
        }
        with self.transaction(write=True) as conn:
            bars = self._bars(
                conn,
                products,
                end - (lookback + 1) * HOUR,
                end,
                cutoff,
                "trade",
                None,
                include_revoked=True,
            )
            body, reasons = calculate_risk(
                products,
                [r for r in bars if r["quality_status"] == "valid"],
                end,
                lookback,
                min_coverage,
                es_alpha,
                horizon,
            )
            reasons.extend(
                f"{row['instrument_id']}:REVOKED:{row['open_time']}"
                for row in bars
                if row["quality_status"] == "invalid"
            )
            for ident in products:
                reasons.extend(self._conflicts(conn, ident, "bar", cutoff))
            if expiry <= pub:
                reasons.append("EXPIRED")
            body.update(
                header(
                    cutoff,
                    pub,
                    expiry,
                    _versions(bars, options),
                    "partial" if reasons else "valid",
                )
            )
            snapshot_id = self._save(conn, "RiskSnapshot", body, bars, options)
            return {
                "risk": body,
                "snapshot_id": snapshot_id,
                "reasons": reasons,
                "status": "NO_NEW_DECISION" if reasons else "READY",
            }
