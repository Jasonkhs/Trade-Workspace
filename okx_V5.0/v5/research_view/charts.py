"""按时间顺序保留每个水平像素区间的高低点。指标始终来自冻结的全量曲线。"""

from __future__ import annotations

from datetime import UTC, datetime

WIDTH = 1080
LEFT = 88
RIGHT = 1040


def extrema(values: list[float], buckets: int = 780) -> list[int]:
    if len(values) <= buckets * 2:
        return list(range(len(values)))
    selected = {0, len(values) - 1}
    for group in range(buckets):
        indices = range(
            group * len(values) // buckets, (group + 1) * len(values) // buckets
        )
        selected.add(min(indices, key=values.__getitem__))
        selected.add(max(indices, key=values.__getitem__))
    return sorted(selected)


def _day(ts):
    return datetime.fromtimestamp(ts / 1000, UTC).strftime("%Y-%m-%d")


def chart(trace):
    equity = [row["equity_curve"] for row in trace]
    benchmark = [row["benchmark"] for row in trace]
    drawdown = [row["drawdown"] for row in trace]
    bottom = min(min(equity), min(benchmark), 1)
    top = max(max(equity), max(benchmark), 1)
    pad = max((top - bottom) * 0.06, 0.01)
    top += pad
    bottom -= pad
    low = min(-0.01, min(drawdown) * 1.08)

    def x(i):
        return LEFT + (RIGHT - LEFT) * i / (len(trace) - 1)

    def y(value):
        return 22 + 198 * (top - value) / (top - bottom)

    def depth(value):
        return 258 + 78 * value / low

    def line(values, height):
        return " ".join(f"{x(i):.1f},{height(values[i]):.1f}" for i in extrema(values))

    grid = []
    for i in range(5):
        value = top - (top - bottom) * i / 4
        py = y(value)
        grid.append(
            f'<path class="grid" d="M{LEFT} {py:.1f} H{RIGHT}"/>'
            f'<text x="74" y="{py + 5:.1f}" text-anchor="end">{value:.3f}</text>'
        )
    for i in range(3):
        value = low * i / 2
        py = depth(value)
        grid.append(
            f'<path class="grid" d="M{LEFT} {py:.1f} H{RIGHT}"/>'
            f'<text x="74" y="{py + 5:.1f}" text-anchor="end">{value:.1%}</text>'
        )
    for i in range(6):
        idx = round((len(trace) - 1) * i / 5)
        px = x(idx)
        anchor = "start" if i == 0 else "end" if i == 5 else "middle"
        grid.append(
            f'<path class="grid" d="M{px:.1f} 22 V220 M{px:.1f} 258 V336"/>'
            f'<text x="{px:.1f}" y="364" text-anchor="{anchor}">{_day(trace[idx]["ts"])}</text>'
        )
    series = [
        f'<path class="base" d="M{LEFT} {y(1):.1f} H{RIGHT}"/>',
        f'<polyline class="hold" points="{line(benchmark, y)}"/>',
        f'<polyline class="equity" points="{line(equity, y)}"/>',
        f'<polygon class="dd-fill" points="{LEFT},258 {line(drawdown, depth)} {RIGHT},258"/>',
        f'<polyline class="dd" points="{line(drawdown, depth)}"/>',
    ]
    for values, cls in ((equity, "eq-dot"), (benchmark, "hold-dot")):
        series.append(
            f'<circle class="{cls}" cx="{RIGHT}" cy="{y(values[-1]):.1f}" r="4"/>'
        )
    return f"""<div class="chart-scroll"><svg role="img" aria-label="策略与买入持有的期初净值均为一，底部显示策略从历史高点的回撤" viewBox="0 0 {WIDTH} 380">
      <title>归一净值及逐时回撤</title>
      <desc>期末净值 {equity[-1]:.4f}，期末持有基准 {benchmark[-1]:.4f}，最大回撤 {abs(min(drawdown)):.2%}。</desc>
      {"".join(grid)}{"".join(series)}</svg></div>"""
