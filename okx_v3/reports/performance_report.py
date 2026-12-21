"""Create a compact performance summary from net return observations."""
from backtest.performance import summarize
def build_report(net_returns):
    return summarize(net_returns)
