"""代码硬闸门：LLM 的结论不能覆盖这里的 drop。"""
import numpy as np
from scipy.stats import norm


def _v(x, default=-np.inf):
    return default if x is None else x


def t_threshold(cfg: dict, n_tried: int) -> float:
    g = cfg["gates"]
    return max(g["min_t_base"], float(norm.isf(g["fwer_alpha"] / (2 * max(n_tried, 1)))))


def judge(info: dict, cfg: dict, n_tried: int) -> dict:
    g = cfg["gates"]
    drops, improves = [], []
    tr, va = info["train"], info["valid"]
    t_min = t_threshold(cfg, n_tried)

    if info["coverage"] < g["min_coverage"]:
        drops.append(f"覆盖率 {info['coverage']:.2f} < {g['min_coverage']}")
    ic = _v(tr["rank_ic_mean"])
    if ic < g["min_train_rank_ic"]:
        drops.append(f"训练集方向校正后 RankIC {ic:.4f} < {g['min_train_rank_ic']}"
                     "（可能与声明方向相反或信号太弱）")
    if _v(tr["rank_icir"]) < g["min_train_icir"]:
        drops.append(f"训练集 ICIR {_v(tr['rank_icir']):.3f} < {g['min_train_icir']}")
    if _v(tr["rank_ic_t"]) < t_min:
        drops.append(f"训练集 IC t 值 {_v(tr['rank_ic_t']):.2f} < 多重检验校正阈值 {t_min:.2f}（累计试验 {n_tried} 次）")
    if ic > 0 and _v(va["rank_ic_mean"]) < (1 - g["max_valid_ic_decay"]) * ic:
        drops.append(f"验证集 RankIC {_v(va['rank_ic_mean']):.4f} 较训练集 {ic:.4f} 衰减超过 {g['max_valid_ic_decay']:.0%}")
    for name, m in (("训练", tr), ("验证", va)):
        if _v(m["net_ann_return"]) <= g["min_net_ann_return"]:
            drops.append(f"{name}集扣费后多空年化收益 {_v(m['net_ann_return'], float('nan')):.3f} ≤ {g['min_net_ann_return']}")

    if not drops:
        if _v(tr["monotonicity"]) < g["min_monotonicity"]:
            improves.append(f"分层收益单调性 {_v(tr['monotonicity'], float('nan')):.2f} < {g['min_monotonicity']}")
        c = info.get("max_abs_corr_with_library")
        if c is not None and abs(c) > g["max_abs_corr_with_library"]:
            improves.append(f"与因子库 {info.get('most_correlated')} 相关性 {c:.2f} > {g['max_abs_corr_with_library']}（冗余）")

    verdict = "drop" if drops else ("improve" if improves else "keep")
    return {"verdict": verdict, "reasons": drops or improves, "t_threshold": round(t_min, 3)}
