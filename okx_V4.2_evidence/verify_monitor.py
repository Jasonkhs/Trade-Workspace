"""核对本机 Demo 只读快照，不提交或调整任何交易。"""

from pathlib import Path
import json
import time
from decimal import Decimal as D
from http.client import HTTPConnection


def get(path, method="GET"):
    http = HTTPConnection("127.0.0.1", 8767, timeout=45)
    try:
        http.request(method, path)
        r = http.getresponse()
        data = r.read()
        if method != "GET":
            assert r.status in (403, 404, 405, 501), r.status
            return r.status
        assert r.status == 200, (path, r.status)
        return data
    finally:
        http.close()


result = {"post_rejected": get("/api/15m", "POST"), "bars": {}}
assert b"<canvas" in get("/")
assert b"risk-panel" in get("/offline")
assert json.loads(get("/api/status"))["readonly"]
for bar in ("1H", "15m"):
    s = json.loads(get("/api/" + bar), parse_float=D)
    assert s["blocked"] and s["bar"] == bar
    candles = s["candles"]
    assert len(candles) > 50 and all(a[0] < b[0] for a, b in zip(candles, candles[1:]))
    assert all(0 < lo <= min(o, c) <= max(o, c) <= hi for t, o, hi, lo, c, v in candles)
    assert 0 <= time.time() * 1000 - s["time"] < 60000
    p = s["position"]
    assert p and p["size"] == D("1.26") and p["mode"] == "isolated"
    assert p["entry"] == 47550 and p["leverage"] == "1"
    assert any(
        r["kind"] == "sl" and r["price"] == 46599 and D(r["size"]) == p["size"]
        for r in p["levels"]
    )
    assert abs((s["mark"] - p["entry"]) * p["btc"] - p["gross"]) < D(".00001")
    assert abs(
        p["gross"] + p["fee"] + p["funding"] + p["other"] - p["exitFee"] - p["net"]
    ) < D(".00001")
    q = s["probe"]
    assert q and q["blocked"] and int(q["cross_leverage"]) == 100
    assert q["regular"]["leverage"] == 3 and q["reduced"]["leverage"] == 2
    assert q["reasons"]
    result["bars"][bar] = dict(
        count=len(candles), utc_ms=s["time"], mark=s["mark"], position=p, probe=q
    )
    print(bar, len(candles), s["mark"], p["net"], q["regular"], q["reasons"])
Path(__file__).with_name("demo-validation.json").write_text(
    json.dumps(result, ensure_ascii=False, default=str, indent=2), encoding="utf8"
)
