"""Compare realized execution costs with model assumptions."""
def analyze_costs(trades):
    """trades: iterable of dicts with expected_cost_pct and realized_cost_pct."""
    rows = list(trades)
    if not rows:
        return {"count": 0, "mean_cost_error_pct": None}
    errors = [float(r["realized_cost_pct"]) - float(r["expected_cost_pct"]) for r in rows]
    return {"count": len(errors), "mean_cost_error_pct": sum(errors)/len(errors),
            "max_cost_error_pct": max(errors)}
