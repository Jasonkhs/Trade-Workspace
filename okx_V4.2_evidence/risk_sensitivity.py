"""离线敏感性分析。保留原小时收益和成本，仅缩放敞口，不模拟新订单。"""

import csv
import json
from decimal import Decimal as D
from pathlib import Path

base = Path(__file__).resolve().parent
root = base.parent / "okx_V4.2"
budget = D(5000)
price = D(47550)
step = D("0.01")
unit = price * D("0.01")
friction = 2 * (D("0.0005") + D("0.0002"))
risk = budget * D("0.0025")
limit = budget * D("0.15")
rate = D("0.02") + friction


def size(amount):
    return min(limit, amount / rate) // (unit * step) * step


def drawdowns(rows, fraction):
    equity = peak = budget
    largest = D(0)
    crossed = {}
    for row in rows:
        equity *= 1 + fraction * D(row["net_return"])
        peak = max(equity, peak)
        drawdown = (peak - equity) / peak * 100
        largest = max(largest, drawdown)
        for trigger in (1, 2, 3):
            if drawdown >= trigger:
                crossed.setdefault(trigger, row["ts"])
    return {"max_drawdown_pct": str(round(largest, 4)), "first_crossing_ms": crossed}


def main():
    normal, reduced = size(risk), size(risk / 2)
    assert normal == D("1.22") and reduced == D("0.61")
    assert normal * unit * rate <= risk < (normal + step) * unit * rate
    result = {"cost_fraction": str(friction), "examples": [], "paths": {}}
    for contracts in (D("1.26"), normal, reduced):
        notional = unit * contracts
        result["examples"].append(
            {
                "contracts": str(contracts),
                "notional": str(notional),
                "loss_usdt_by_adverse_move_pct": {
                    n: str(notional * (D(n) / 100 + friction)) for n in (2, 3, 5)
                },
            }
        )
    for strategy in ("ema", "factor"):
        sample = root / "tests/fixtures" / f"baseline_{strategy}_600.csv"
        with sample.open(encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        assert len(rows) == 600
        assert all(
            int(b["ts"]) - int(a["ts"]) == 3600000 for a, b in zip(rows, rows[1:])
        )
        assert all(abs(D(row["position"])) <= 1 for row in rows)
        result["paths"][strategy] = {
            str(fraction): drawdowns(rows, fraction)
            for fraction in (
                D(1),
                limit / budget,
                normal * unit / budget,
                reduced * unit / budget,
            )
        }
    report = json.dumps(result, indent=2)
    (base / "risk_sensitivity.json").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()
