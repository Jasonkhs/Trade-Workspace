"""只读的 BTC 永续模拟账户看板。启动方式见同目录下的页面。"""
import argparse
import json
import math
import sqlite3
import sys
import time
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from dashboard.launcher import DEFAULT_DB, profile_id  # noqa: E402
from dashboard.position_checks import check_funding, check_protection  # noqa: E402
from execution.okx_client import OKXClient  # noqa: E402

SYMBOL = "BTC-USDT-SWAP"
BARS = ("5m", "15m", "1H", "4H", "1Dutc")
ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


def ledger(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        latch = db.execute("SELECT active FROM safety_latches WHERE latch_id=1").fetchone()
        rows = db.execute("""
            SELECT filled_at_ms, f.side, contracts, price, fee_usdt, realized_pnl
            FROM ledger_fills f JOIN ledger_orders USING(client_order_id)
            WHERE instrument=? ORDER BY filled_at_ms DESC LIMIT 100
        """, (SYMBOL,)).fetchall()
    return {"blocked": bool(latch and latch[0]), "fills": rows}


def position_data(row, orders, multiplier, rate):
    size = Decimal(row["pos"])
    mark = Decimal(row["markPx"])
    exit_fee = abs(size) * multiplier * mark * rate
    realized = Decimal(row["realizedPnl"])
    gross = Decimal(row["upl"])
    fee = Decimal(row["fee"])
    funding = Decimal(row["fundingFee"])
    side = "sell" if size > 0 else "buy"
    levels = []
    for order in orders:
        try:
            if (order["instId"] != SYMBOL or order["side"] != side
                    or order["state"] != "live" or order["posSide"] != row["posSide"]
                    or order.get("tdMode") != row["mgnMode"]
                    or str(order.get("reduceOnly")).lower() != "true"):
                continue
            for kind in ("tp", "sl"):
                price = order.get(kind + "TriggerPx")
                if not price:
                    continue
                try:
                    value = float(price)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(value) and value > 0:
                    levels.append({"kind": kind, "price": value, "size": order.get("sz")})
        except (KeyError, TypeError, ValueError):
            continue
    return dict(size=float(size), btc=float(abs(size) * multiplier), opened=int(row["cTime"]),
                entry=float(row["avgPx"]), leverage=row["lever"], mode=row["mgnMode"],
                breakeven=float(row["bePx"]) if row.get("bePx") else None,
                gross=float(gross), fee=float(fee), funding=float(funding),
                other=float(realized - fee - funding), exitFee=float(exit_fee),
                net=float(gross + realized - exit_fee), rate=float(rate), levels=levels)


def snapshot(client, bar, db=DEFAULT_DB):
    if client.demo is not True:
        raise ValueError("Demo required")
    data = ledger(db)
    positions = [p for p in client.positions() if p["instId"] == SYMBOL and Decimal(p["pos"])]
    protection_row = None
    protection_orders = []
    if positions:
        row, = positions
        if row["posSide"] != "net":
            raise ValueError("net mode required")
        instrument, = client.instruments(inst_id=SYMBOL)
        fee, = client.trade_fee("BTC-USDT")
        group, = [g for g in fee["feeGroup"] if g["groupId"] == instrument["groupId"]]
        orders = client.pending_algo_orders("conditional") + client.pending_algo_orders("oco")
        protection_row, protection_orders = row, orders
        data["position"] = position_data(row, orders, Decimal(instrument["ctVal"]),
                                         -Decimal(group["taker"]))
        mark = float(row["markPx"])
    else:
        data["position"] = None
        mark = float(client.mark_price(SYMBOL)[0]["markPx"])
    candles = sorted([[int(r[0]), *map(float, r[1:6])] for r in client.candles(SYMBOL, bar, 200)])
    now = int(time.time() * 1000)
    if protection_row is None:
        data["protection"] = {"state": "flat", "contracts": None}
        data["funding_check"] = {"state": "flat", "local": None, "delta": None}
    else:
        try:
            data["protection"] = check_protection(protection_row, protection_orders)
        except Exception:
            data["protection"] = {"state": "unknown", "contracts": None}
        try:
            data["funding_check"] = check_funding(db, protection_row, now_ms=now)
        except Exception:
            data["funding_check"] = {"state": "unknown", "local": None, "delta": None}
    duration = dict(zip(BARS, (5, 15, 60, 240, 1440)))[bar] * 60000
    if not candles or not 0 <= now - candles[-1][0] < duration + 60000:
        raise ValueError("stale candles")
    if not math.isfinite(mark) or mark <= 0:
        raise ValueError("invalid mark")
    return dict(data, candles=candles, mark=mark, time=now, duration=duration, bar=bar)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_port
        if self.headers.get("Host") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return self.send_error(403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return self.send_error(403)
        if self.path in ASSETS:
            filename, mime = ASSETS[self.path]
            body = (HERE / filename).read_bytes()
        elif self.path in {"/api/" + bar for bar in BARS}:
            mime = "application/json"
            bar = self.path.split("/")[-1]
            try:
                with self.server.lock:
                    cache = self.server.cache
                    if bar not in cache or time.monotonic() - cache[bar][0] > 8:
                        data = snapshot(self.server.client, bar, self.server.db)
                        encoded = json.dumps(data, allow_nan=False).encode()
                        cache[bar] = time.monotonic(), encoded
                    body = cache[bar][1]
            except Exception as exc:
                print(type(exc).__name__, getattr(exc, "code", ""), flush=True)
                return self.send_error(503)
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("X-Dashboard-Profile", self.server.profile)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--demo-env", type=Path, required=True)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.db = args.db.resolve()
        server.profile = profile_id(server.db, args.demo_env)
        server.client = OKXClient.from_demo_env(args.demo_env)
        server.client.timeout = 6
        server.lock = Lock()
        server.cache = {}
        server.serve_forever()
