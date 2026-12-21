"""报告模块：HTML + Markdown 报告与 csv/json 机器产物。

契约入口（architecture.md）::

    write_report(results: dict, output_dir: str | Path, config: dict) -> dict[str, str]

``results`` 由 main.py 组装，本模块只做渲染与落盘，不改数值。产物：

- ``report.md`` / ``report.html``（自包含，图片 base64 内嵌）；
- ``data/*.csv|json``：ic_series / scores / fdr / 相关性 / 增量 IC / 模型对比 /
  分段指标 / 场景对照 / 覆盖率 / 因子元数据 / resolved_config / meta /
  diagnostics；
- ``figures/*.png``：IC 时序、分层净值、IC 衰减、相关性热图、模型对比、
  TreeSHAP 摘要、（若回测可用）净值与场景图。

纪律：报告显式标注 synthetic engineering-only、真实数据 API 可选未接入、
真实实盘未验证；训练/验证/样本外分段分别展示，禁止把全样本说成 OOS。
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt

# Windows 中文图例/标题字体回退，避免缺字形警告
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
import numpy as np
import pandas as pd

__all__ = ["write_report"]

# 各模块设计/PIT/局限说明（报告正文明文展示）
MODULE_NOTES = {
    "data": (
        "设计：合成数据生成器 + PIT 快照（available_at<=as_of 先筛后取最新版）。"
        "PIT：市值晚发布 6h、退市公告在公告时点后才可见、解锁按公布时间。"
        "局限：合成数据不能证明任何真实市场结论。"
    ),
    "factors": (
        "设计：注册表统一 8 因子，宽表输出并按当日币池掩码。"
        "PIT：只用 T 收盘及之前已发布数据；执行由下游用 open[T+1]。"
        "局限：方向先验来自经济逻辑，不因评估表现翻转。"
    ),
    "preprocess": (
        "设计：缩尾→缺失填0(带覆盖标记)→市值/板块中性化(不足降级)→标准化→方向统一。"
        "PIT：逐日调用 get_universe 与最近已发布市值，不未来回填。"
        "局限：市值因子豁免自中性化；截面统计仅当日。"
    ),
    "evaluation": (
        "设计：RankIC+HAC t、不重叠分层净值、IC 衰减、换手、行情/市值稳定性、"
        "增量正交 IC、BH-FDR。PIT：标签显式成熟时间(available_at/label_end)。"
        "局限：重叠 IC 用 HAC 缓解但不消除小样本偏；合成数据不证明因子有效。"
    ),
    "combine": (
        "设计：equal/成熟 ICIR/WLS+Ridge FM+EWMA/LightGBM(滚动+日期分组Purged K-Fold/Embargo+"
        "原生 TreeSHAP)。PIT：训练只用 available_at<=date 且 label_end+embargo"
        "<=date 的成熟标签。局限：历史不足时明确降级 equal，绝不伪造 ML 结果。"
    ),
    "risk": (
        "设计：结构化风险模型 Σ=B·F·Bᵀ+Δ，因子为市场(BTC Beta)/板块/规模/动量；"
        "因子收益逐日截面岭回归，F 与 Δ 用 EWMA，F 再做 Ledoit-Wolf 收缩并做 PSD 裁剪。"
        "PIT：协变量只用 T 及之前已发布数据，市场代理优先真实 BTC。"
        "局限：Beta/协方差为滚动估计，均值回归与结构突变会造成偏差；退化样本退回对角协方差"
        "并在诊断标记，不等价于完整风险模型。"
    ),
    "optimize": (
        "设计：CVXPY 均值-方差 + 换手惩罚 + 平方根参与率冲击（每美元滑点 coef·sqrt(参与率)）"
        "+ 资金费率；硬约束含美元/Beta 中性、单币 5%、板块 10%、gross 1.5、参与率与换手上限。"
        "PIT：用 T 收盘的 alpha/风险/ADV/资金费率，执行价 open[T+1]。"
        "局限：冲击参数为研究近似而非真实盘口校准；求解不可行时零成交持有上期并显式报告残差，"
        "不会静默放宽硬约束。"
    ),
    "backtest": (
        "设计：按持仓数量自融资记账的日频回测，周调仓、T 信号 open[T+1] 执行；"
        "手续费与滑点按实际成交名义本金计，冲击成本为平方根参与率近似（非真实盘口/订单簿）。"
        "PIT：不读取未来标签，退市持仓按回收价结算、强平后永久停止。"
        "局限：资金费率按 bar 内基准价近似、盘中只有 open/close/high/low 四条价格，"
        "无法刻画真实成交时序与部分成交；场景冲击是类比情景，非历史真实回放。"
    ),
}

REAL_MODULE_NOTES = {
    "data": (
        "设计：Binance 公开归档（USDT 线性永续日线 + 真实 funding），ZIP 强制 .CHECKSUM 校验；"
        "标签 date=bar_end，available_at=bar_end，执行按整根日线延迟。"
        "PIT：按 available_at 先筛后取最新；退市只在最后一根真实 bar 之后剔除。"
        "局限：无 PIT 市值/OI/解锁来源（market/unlocks 为空表），归档保留由交易所决定。"
    ),
    "factors": (
        "设计：注册表 8 因子中仅启用 5 个（动量/反转/MAX/Amihud/funding）；"
        "size/OI/解锁因子因无 PIT 数据源停用并记录。"
        "PIT：只用 T 收盘及之前已发布数据，方向先验固定、不按评估表现翻转。"
        "局限：因子覆盖依赖公开归档字段，资金费率的非 8h 结算口径待修复。"
    ),
    "preprocess": (
        "设计：缩尾→缺失填 0（保留覆盖标记）→标准化→方向统一；"
        "无市值/板块历史时禁用中性化，仅 zscore + 截距，并在逐日诊断记录降级原因。"
        "PIT：逐日调用 get_universe，不使用未来回填。"
        "局限：缺少 size/sector 中性化，组合会保留相应暴露。"
    ),
    "optimize": (
        "设计：CVXPY 均值-方差 + 换手惩罚 + 平方根参与率冲击 + 资金费率；"
        "硬约束为美元/Beta 中性、单币上限、gross、参与率与换手上限。"
        "PIT：用 T 收盘的 alpha/风险/ADV/资金费率，执行价在 T 之后的日线 open。"
        "局限：冲击参数为研究近似；求解不可行时零成交持有上期并显式报告残差。"
    ),
    "backtest": (
        "设计：按持仓自融资记账的日频回测，周调仓；执行时点为研究观测假设"
        "（信号 bar_end 之后第 1 根日线 open，即 open[T+2]），不是实测交易所发布延迟。"
        "PIT：不读取未来标签；末端缺数据按最后 close 结算，并单列敞口估算（非重跑敏感性）。"
        "局限：日线仅 OHLC，无法还原盘中路径；冲击成本为研究近似；"
        "资金费率只使用 8h 结算事件，非 8h 事件被剔除（缺口单列，不当作 0 费率）。"
    ),
}

SYNTHETIC_DISCLAIMERS = [
    (
        "本报告全部基于合成数据（engineering-only）：只验证工程正确性，"
        "不能证明策略盈利、因子有效性或上线就绪。"
    ),
    "真实数据 API 属可选后续，本运行未接入任何交易所/数据商。",
    "真实实盘执行（滑点、费率、对手方、强平）未经任何真实验证。",
    (
        "分段指标按训练/验证/样本外(OOS)时间划分展示；全样本指标均明确标注"
        "“全样本”，严禁解读为 OOS。"
    ),
]


def _disclaimers(meta: dict) -> list[str]:
    """按数据源生成结论边界；真实数据运行不得沿用合成数据的免责声明。"""

    if str(meta.get("data_source")) != "binance":
        return list(SYNTHETIC_DISCLAIMERS)
    return [
        (
            "本报告基于 Binance 公开归档（USDT 线性永续日线 + 该合约真实 funding）的可核验基线："
            "数据链路与口径可复现，但不证明策略盈利、因子有效性或上线就绪。"
        ),
        (
            f"标的池为 {meta.get('cohort_id')} 冻结 cohort（"
            f"{meta.get('cohort_size')} 个合约，含其后离场者、不补新人），"
            "是初始时点流动性池，不是全市场动态 top100，也不是市值池。"
        ),
        (
            "无 PIT 市值/OI/解锁来源："
            f"{', '.join(meta.get('disabled_factors') or []) or '相关因子'} 已停用；"
            "size 中性化、市值加权、sector 历史去均值均禁用，仅 zscore + 截距；"
            "market/unlocks 为空表，未用任何合成值填补。"
        ),
        (
            "执行时点为研究观测假设：信号 bar_end 之后使用下一根日线 open"
            "（配置 execution_delay_days），不是实测交易所发布延迟；"
            "实盘滑点/费率/对手方/强平未经真实验证。"
        ),
        (
            "全样本与样本外(OOS)指标必须分开读：分段结果按冻结日期切分，"
            "全样本数字不得表述为 OOS。"
        ),
    ]


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _df_to_md(df: pd.DataFrame, floatfmt: str = "{:.5g}") -> str:
    if df is None or df.empty:
        return "*(空)*"
    d = df.copy()
    for c in d.columns:
        if pd.api.types.is_float_dtype(d[c]):
            d[c] = d[c].map(lambda v: floatfmt.format(v) if pd.notna(v) else "—")
    header = (
        "| "
        + " | ".join([str(d.index.name or "")] + [str(c) for c in d.columns])
        + " |"
    )
    sep = "|" + "---|" * (len(d.columns) + 1)
    rows = [
        "| " + " | ".join([str(i)] + [str(v) for v in r]) + " |"
        for i, r in zip(d.index, d.values)
    ]
    return "\n".join([header, sep, *rows])


def _fig_to_b64(path: Path) -> str:
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{data}"


def _md_to_html(md: str, fig_dir: Path) -> str:
    """极简 Markdown 渲染：标题/段落/列表/表格/图片(base64 内嵌)。"""
    html: list[str] = []
    lines = md.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("### "):
            html.append(f"<h3>{line[4:]}</h3>")
        elif line.startswith("## "):
            html.append(f"<h2>{line[3:]}</h2>")
        elif line.startswith("# "):
            html.append(f"<h1>{line[2:]}</h1>")
        elif line.startswith("!["):
            alt = line[2 : line.index("]")]
            src = line[line.index("(") + 1 : line.rindex(")")]
            b64 = _fig_to_b64(fig_dir / src)
            html.append(f'<p><img alt="{alt}" src="{b64}" style="max-width:100%"/></p>')
        elif line.startswith("- "):
            html.append("<ul>")
            while i < len(lines) and lines[i].startswith("- "):
                html.append(f"<li>{lines[i][2:]}</li>")
                i += 1
            html.append("</ul>")
            continue
        elif line.startswith("|"):
            tbl: list[str] = []
            while i < len(lines) and lines[i].startswith("|"):
                tbl.append(lines[i])
                i += 1
            cells = [
                [c.strip() for c in r.strip("|").split("|")]
                for r in tbl
                if not set(r) <= set("|- ")
            ]
            if cells:
                head = cells[0]
                body = [r for r in cells[2:]] if len(cells) > 2 else []
                html.append(
                    "<table><thead><tr>"
                    + "".join(f"<th>{h}</th>" for h in head)
                    + "</tr></thead>"
                )
                html.append("<tbody>")
                for r in body:
                    html.append("<tr>" + "".join(f"<td>{v}</td>" for v in r) + "</tr>")
                html.append("</tbody></table>")
            continue
        elif line.strip() == "":
            pass
        else:
            html.append(f"<p>{line}</p>")
        i += 1
    return "\n".join(html)


# --------------------------------------------------------------------------- #
# 图
# --------------------------------------------------------------------------- #
def _make_figures(results: dict, fig_dir: Path) -> list[str]:
    fig_dir.mkdir(parents=True, exist_ok=True)
    made: list[str] = []
    models = results.get("models", {})

    # 1) 各模型 IC 时序
    ic_data = {
        m: r.get("ic_series")
        for m, r in models.items()
        if isinstance(r.get("ic_series"), pd.Series) and len(r["ic_series"])
    }
    if ic_data:
        fig, ax = plt.subplots(figsize=(10, 4))
        for m, s in ic_data.items():
            ax.plot(
                s.index,
                s.rolling(10, min_periods=3).mean().values,
                label=f"{m} (10期MA)",
            )
        ax.axhline(0, color="k", lw=0.5)
        ax.legend()
        ax.set_title("模型得分 RankIC 时序（滚动均值）")
        fig.tight_layout()
        fig.savefig(fig_dir / "ic_series.png", dpi=110)
        plt.close(fig)
        made.append("ic_series.png")

    # 2) 单因子：分层净值（按 |t_hac| 排序取前 4 因子）
    per_factor = results.get("evaluation", {}).get("per_factor", {})
    if per_factor:
        ranked = sorted(
            per_factor.items(),
            key=lambda kv: abs(kv[1]["summary"].get("t_hac", np.nan) or 0),
            reverse=True,
        )[:4]
        fig, axes = plt.subplots(2, 2, figsize=(11, 7))
        for ax, (name, r) in zip(axes.ravel(), ranked):
            qn = r.get("quantile_returns", {})
            key = next((k for k in qn if k.startswith("n=5")), None)
            if key:
                for qname, nav in qn[key].get("nav", {}).items():
                    ax.plot(nav.index, nav.values, label=qname, lw=1)
                ax.set_title(f"{name} 分层净值(不重叠)")
                ax.legend(fontsize=7)
        fig.tight_layout()
        fig.savefig(fig_dir / "quantile_nav.png", dpi=110)
        plt.close(fig)
        made.append("quantile_nav.png")

        # 3) IC 衰减
        fig, ax = plt.subplots(figsize=(8, 3.5))
        for name, r in per_factor.items():
            dec = r.get("decay")
            if isinstance(dec, pd.Series) and len(dec):
                ax.plot([str(k) for k in dec.index], dec.values, marker="o", label=name)
        ax.set_title("单因子 IC 衰减（多 horizon 标签）")
        ax.legend(fontsize=7)
        fig.tight_layout()
        fig.savefig(fig_dir / "ic_decay.png", dpi=110)
        plt.close(fig)
        made.append("ic_decay.png")

    # 4) 相关性热图
    corr = results.get("correlation")
    if isinstance(corr, pd.DataFrame) and corr.size:
        fig, ax = plt.subplots(figsize=(6.5, 5.5))
        im = ax.imshow(corr.to_numpy(dtype=float), vmin=-1, vmax=1, cmap="coolwarm")
        ax.set_xticks(range(len(corr.columns)))
        ax.set_xticklabels(corr.columns, rotation=45, ha="right", fontsize=8)
        ax.set_yticks(range(len(corr.index)))
        ax.set_yticklabels(corr.index, fontsize=8)
        fig.colorbar(im)
        ax.set_title("因子截面相关性（逐日 Spearman 均值）")
        fig.tight_layout()
        fig.savefig(fig_dir / "correlation.png", dpi=110)
        plt.close(fig)
        made.append("correlation.png")

    # 5) 模型对比
    comp = results.get("model_comparison")
    if isinstance(comp, pd.DataFrame) and len(comp):
        fig, axes = plt.subplots(1, 2, figsize=(11, 4))
        cols = [c for c in ("ic_mean", "bt_sharpe") if c in comp.columns]
        for ax, c in zip(axes, cols):
            ax.bar(comp.index.astype(str), comp[c].astype(float).values)
            ax.set_title(c)
            ax.axhline(0, color="k", lw=0.5)
        fig.tight_layout()
        fig.savefig(fig_dir / "model_comparison.png", dpi=110)
        plt.close(fig)
        made.append("model_comparison.png")

    # 6) TreeSHAP 摘要（跨调仓日平均 mean_abs_contribution）
    shap_rows = {}
    for m, r in models.items():
        for d in r.get("diagnostics", []):
            sh = d.get("lightgbm_shap", {}).get("mean_abs_contribution")
            if isinstance(sh, dict):
                for k, v in sh.items():
                    shap_rows.setdefault(k, []).append(float(v))
    if shap_rows:
        ser = pd.Series({k: np.mean(v) for k, v in shap_rows.items()}).sort_values()
        fig, ax = plt.subplots(figsize=(8, 3.5))
        ax.barh(ser.index.astype(str), ser.values)
        ax.set_title("LightGBM TreeSHAP 平均绝对贡献（pred_contrib，跨调仓日）")
        fig.tight_layout()
        fig.savefig(fig_dir / "shap.png", dpi=110)
        plt.close(fig)
        made.append("shap.png")

    # 7) 回测净值 / 场景
    bt = results.get("backtest", {})
    navs = {
        k: v.get("metrics", {}).get("nav")
        for k, v in bt.items()
        if isinstance(v, dict)
        and isinstance(v.get("metrics"), dict)
        and isinstance(v.get("metrics", {}).get("nav"), pd.Series)
    }
    if navs:
        fig, ax = plt.subplots(figsize=(10, 4))
        for k, s in navs.items():
            ax.plot(s.index, s.values, label=k, lw=1)
        ax.legend(fontsize=7)
        ax.set_title("回测净值（组合层）")
        fig.tight_layout()
        fig.savefig(fig_dir / "backtest_nav.png", dpi=110)
        plt.close(fig)
        made.append("backtest_nav.png")

    scen = results.get("scenarios")
    if isinstance(scen, pd.DataFrame) and len(scen) and "sharpe" in scen.columns:
        fig, ax = plt.subplots(figsize=(10, 4))
        ax.bar(scen.index.astype(str), scen["sharpe"].astype(float).values)
        ax.set_title("场景对照 Sharpe（真实重跑）")
        ax.axhline(0, color="k", lw=0.5)
        fig.tight_layout()
        fig.savefig(fig_dir / "scenarios.png", dpi=110)
        plt.close(fig)
        made.append("scenarios.png")

    return made


def _status_banner(meta: dict) -> list[str]:
    """结果状态横幅：被标记为 invalidated 的运行必须置顶说明，不能用数字下结论。"""

    status = str(meta.get("run_status") or "valid")
    if not status.startswith("invalidated"):
        return []
    return [
        "\n## ⛔ 结果状态：invalidated_pending_funding_fix\n",
        (
            "- 本运行的资金费率处理有已知错误：非 8h 结算事件被整体剔除，"
            "导致账本中相关时段的资金费现金流缺失（不是 0 费率）。"
        ),
        (
            "- 因此本报告的收益/Sharpe/回撤（含 2025 OOS 数字）**不得作为结论**，"
            "仅保留为待修复的中间结果。"
        ),
        (
            "- 零回收敏感性当前只是敞口估算，且 positions 列疑似为权重而非 units，"
            "金额不可用；修复后将作为真实场景重跑。"
        ),
        (
            "- 修复并合并审查问题后重跑的版本属于**纠错验证**，"
            "不是“全新未见样本外”；配置变更会保留旧 hash 与新版本号。"
        ),
    ]


def _run_version_md(meta: dict) -> list[str]:
    frozen = meta.get("config_frozen") or {}
    lines = [
        (
            f"- 运行状态：{meta.get('run_status', 'valid')}；"
            f"配置版本：{frozen.get('version', 'v1')}；"
            f"config sha256：{frozen.get('sha256', 'n/a')}"
        ),
    ]
    if meta.get("run_mode"):
        lines.append(f"- 运行性质：{meta['run_mode']}")
    if "revalidation" in str(meta.get("run_status", "")) or "revalidation" in str(
        meta.get("run_mode", "")
    ):
        lines.append(
            "- 本运行属于**已见 OOS 后的纠错复核**：只修资金费/退市/分段口径，"
            "未做任何参数优化或因子方向翻转；不得表述为“全新未见样本外”。"
        )
    return lines


# --------------------------------------------------------------------------- #
# 真实数据口径与事实
# --------------------------------------------------------------------------- #
def _real_facts_md(real: dict) -> list[str]:
    """渲染真实公开数据运行的口径、质量与未覆盖项；没有事实就不写结论。"""

    lines: list[str] = ["\n## 数据与口径（真实公开数据运行）\n"]
    archive = real.get("archive", {}) or {}
    archive_bits = [
        f"{archive['n_files']} 个已校验归档文件" if archive.get("n_files") else None,
        f"{archive['n_requests']} 次请求" if archive.get("n_requests") else None,
        f"{archive['n_cache_hits']} 次缓存命中"
        if archive.get("n_cache_hits")
        else None,
    ]
    archive_text = "、".join(item for item in archive_bits if item) or "公开归档"
    lines.append(
        f"- 数据源：Binance 公开归档（USDT 线性永续日线 + 真实 funding）；{archive_text}；"
        "全部 ZIP 通过 .CHECKSUM sha256 校验（缺校验即失败）。"
    )
    cohort = real.get("cohort", {})
    if cohort:
        lines.append(
            f"- 标的池：{cohort.get('cohort_id')}；规则：{cohort.get('rule')}；"
            f"入选 {len(cohort.get('selected', []))} 个（含基准 {cohort.get('benchmark')}）。"
        )
        lines.append(f"- 池内合约：{', '.join(cohort.get('selected', []))}")
        excluded = (cohort.get("exclusions") or {}).get("identity") or {}
        if excluded:
            lines.append(
                "- 身份复用静态排除（不按未来价格优选）："
                + "；".join(f"{k}（{v}）" for k, v in excluded.items())
            )
    disabled = real.get("disabled_factors") or []
    if disabled:
        lines.append(
            f"- 停用因子：{', '.join(disabled)}（无 PIT 市值/OI/解锁来源）；"
            "market/unlocks 为空表，size 中性化、市值加权、sector 历史去均值禁用，"
            "预处理仅 zscore + 截距。"
        )
    quality = real.get("quality", {})
    if quality:
        lines.append(
            f"- 覆盖：{quality.get('n_symbols')} 个合约、{quality.get('n_price_rows')} 根日线、"
            f"{quality.get('n_funding_rows')} 条 8h funding；"
            f"坏 OHLC {quality.get('n_bad_ohlc')} 条、缺口合约 {quality.get('n_gap_symbols')} 个。"
        )
        terminal = quality.get("terminal_truncated_symbols") or []
        if terminal:
            lines.append(
                f"- 末端提前结束：{', '.join(terminal)}（疑为改名/迁移），按最后 close 结算；"
                "未纳入后继合约。"
            )
    execution = real.get("execution") or {}
    if execution:
        lines.append(
            "- 执行时点（研究观测假设，非实测延迟）："
            f"检查 {execution.get('n_checked')} 个 (bar, 执行日) 组合，"
            f"最小间隔 {execution.get('min_delay_hours')} 小时，"
            f"严格晚于 signal availability={execution.get('strictly_later')}。"
        )
    audit = real.get("funding_audit") or {}
    if audit:
        raw_total = int(sum(v.get("raw_events", 0) for v in audit.values()))
        got_total = int(sum(v.get("ingested_events", 0) for v in audit.values()))
        intervals: dict[str, int] = {}
        for item in audit.values():
            for key, count in (item.get("interval_counts") or {}).items():
                intervals[key] = intervals.get(key, 0) + int(count)
        missing_total = int(real.get("funding_missing_days_total", 0))
        lines.append(
            f"- 资金费保留**全部真实结算事件**（现金流用原始每事件费率，不缩放）："
            f"raw {raw_total} → ingested {got_total}；区间分布 {intervals}。"
            "`rate_per_8h` 仅供因子归一（= 原始费率 × 8 / interval）。"
        )
        if missing_total:
            symbols_with_gaps = [
                name
                for name, item in audit.items()
                if int(item.get("n_missing_days", 0)) > 0
            ]
            lines.append(
                f"- **资金费缺失日期告警**：{missing_total} 个合约-日无结算事件"
                f"（{', '.join(symbols_with_gaps[:6])}…）；这些日期是数据缺口，"
                "不得当作真实 0 费率。"
            )
        placeholders = [
            (name, item)
            for name, item in audit.items()
            if int(item.get("n_after_price_end", 0)) > 0
        ]
        tails = int(quality.get("zero_volume_tail_days_total", 0) or 0)
        if placeholders or tails:
            lines.append(
                "- **归档异常（已标记，未静默使用）**："
                f"{len(placeholders)} 个合约在价格序列结束后仍输出常数资金费占位值"
                f"（{', '.join(name for name, _ in placeholders[:6])}），"
                f"零成交额尾部共 {tails} 个 bar 已从价格序列截断。"
            )
            for name, item in placeholders[:6]:
                lines.append(
                    f"  - {name}：价格止于 {item.get('price_last')}，"
                    f"资金费续到 {item.get('funding_last')}，"
                    f"端点后 {item.get('n_after_price_end')} 条且常数占位="
                    f"{item.get('tail_constant_placeholder')}；"
                    f"事件序列哈希 {item.get('series_sha256')}（按 symbol 独立）"
                )
    breaks = real.get("segment_breaks") or []
    if breaks:
        lines.append(
            f"- 断档/单位跳变：{len(breaks)} 处；旧 segment 以最后 close 结算、"
            "新 segment 视为新上市（不把跳变当收益）。"
        )
        for item in breaks[:5]:
            lines.append(
                f"  - {item['symbol']}：{item['segment_end']} → {item['next_start']}，"
                f"价格比 {item['price_ratio']:.4g}，"
                f"疑似单位跳变={item['unit_jump_suspected']}"
            )
    caveats = real.get("caveats") or []
    if caveats:
        lines.append("- 已知口径风险（审查中，未在本报告内修正）：")
        lines.extend(f"  - {item}" for item in caveats)
    seg = real.get("segment_performance")
    if isinstance(seg, pd.DataFrame) and len(seg):
        lines.append("\n### 分段业绩（冻结划分，策略 vs BTC）\n")
        lines.append(_df_to_md(seg.reset_index()))
    return lines


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def write_report(results: dict, output_dir: str | Path, config: dict) -> dict[str, str]:
    """渲染并落盘全部产物，返回 {相对路径: 绝对路径} 字典。"""
    out = Path(output_dir)
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "figures").mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}

    def _save_df(df: pd.DataFrame, rel: str) -> None:
        path = out / rel
        df.to_csv(path)
        written[rel] = str(path)

    def _save_json(obj, rel: str) -> None:
        path = out / rel
        path.write_text(
            json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        written[rel] = str(path)

    # ---- 机器产物 ---- #
    meta = results.get("meta", {})
    _save_json(meta, "data/meta.json")
    _save_json(results.get("resolved_config", config), "data/resolved_config.json")

    fm = results.get("factor_metadata")
    if isinstance(fm, pd.DataFrame):
        _save_df(fm, "data/factor_metadata.csv")
    cov = results.get("coverage")
    if isinstance(cov, pd.DataFrame):
        _save_df(cov, "data/coverage.csv")
    ev = results.get("evaluation", {})
    if isinstance(ev.get("fdr"), pd.DataFrame):
        _save_df(ev["fdr"], "data/fdr.csv")
    per_factor = ev.get("per_factor", {})
    if per_factor:
        _save_df(
            pd.DataFrame({n: r["summary"] for n, r in per_factor.items()}).T,
            "data/factor_summary.csv",
        )
        for n, r in per_factor.items():
            s = r.get("ic_series")
            if isinstance(s, pd.Series):
                _save_df(s.rename(n).to_frame(), f"data/ic_series__{n}.csv")
    if isinstance(results.get("correlation"), pd.DataFrame):
        _save_df(results["correlation"], "data/correlation.csv")
    inc = results.get("incremental")
    if isinstance(inc, pd.DataFrame):
        _save_df(inc, "data/incremental_ic.csv")
    if isinstance(results.get("model_comparison"), pd.DataFrame):
        _save_df(results["model_comparison"], "data/model_comparison.csv")
    if isinstance(results.get("segment_metrics"), pd.DataFrame):
        _save_df(results["segment_metrics"], "data/segment_metrics.csv")
    if isinstance(results.get("scenarios"), pd.DataFrame):
        _save_df(results["scenarios"], "data/scenarios.csv")
    if isinstance(results.get("scenarios_oos"), pd.DataFrame) and len(
        results["scenarios_oos"]
    ):
        _save_df(results["scenarios_oos"], "data/scenarios_oos.csv")
    if isinstance(results.get("segment_performance"), pd.DataFrame) and len(
        results["segment_performance"]
    ):
        _save_df(results["segment_performance"], "data/segment_performance.csv")
    for m, r in results.get("models", {}).items():
        sc = r.get("scores")
        if isinstance(sc, pd.DataFrame):
            _save_df(sc, f"data/scores__{m}.csv")
        ics = r.get("ic_series")
        if isinstance(ics, pd.Series):
            _save_df(ics.rename("ic").to_frame(), f"data/ic_series__{m}.csv")
    _save_json(results.get("model_diagnostics", {}), "data/model_diagnostics.json")
    # 回测账本独立 CSV（核账用，非仅 JSON 序列化）
    bt = results.get("backtest", {})
    bt_summary = {}
    for k, v in bt.items():
        if not isinstance(v, dict):
            continue
        bt_summary[k] = {
            "status": v.get("status"),
            "metrics": {
                kk: vv
                for kk, vv in v.get("metrics", {}).items()
                if not isinstance(vv, (pd.DataFrame, pd.Series))
            },
            "diagnostics": v.get("diagnostics"),
        }
        if v.get("status") == "ok":
            safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(k))
            for name in ("ledger", "positions", "trades", "attribution"):
                frame = v.get(name)
                if isinstance(frame, pd.DataFrame) and len(frame):
                    _save_df(frame, f"data/backtest__{safe}__{name}.csv")
    _save_json(bt_summary, "data/backtest_summary.json")
    if isinstance(results.get("pipeline_errors"), list):
        _save_json(results["pipeline_errors"], "data/pipeline_errors.json")

    # ---- 图 ---- #
    figures = _make_figures(results, out / "figures")

    # ---- Markdown 报告 ---- #
    md: list[str] = []
    md.append("# 加密货币截面多因子研究系统 —— 研究报告")
    md.append(
        f"\n生成时间：{meta.get('generated_at')}　运行时长：{meta.get('run_seconds')}s　"
        f"数据源：{meta.get('data_source')}　样本：{meta.get('n_days')} 天 × "
        f"{meta.get('n_symbols')} 币（{meta.get('date_range')}）"
    )
    md.append("\n## ⚠️ 结论边界（必读）\n")
    md.extend(f"- {d}" for d in _disclaimers(meta))
    md.extend(_status_banner(meta))

    md.append("\n## 运行元信息\n")
    md.append(f"- 随机种子：{meta.get('seed')}；配置文件：{meta.get('config_path')}")
    md.append(f"- 依赖版本：{meta.get('deps')}")
    md.extend(_run_version_md(meta))
    md.append(
        f"- 分段划分：{results.get('segments')}（train/validation/oos，按日期序；边界闭区间）"
    )

    real = results.get("real_facts") or {}
    if real:
        md.extend(_real_facts_md(real))

    md.append("\n## 模块说明（设计 / PIT 防泄漏 / 局限）\n")
    notes = dict(MODULE_NOTES)
    if str(meta.get("data_source")) == "binance":
        notes.update(REAL_MODULE_NOTES)
    for name, note in notes.items():
        md.append(f"- **{name}**：{note}")

    md.append("\n## 一、因子层\n")
    if isinstance(fm, pd.DataFrame) and len(fm):
        view = fm.set_index("name") if "name" in fm.columns else fm
        cols = [c for c in ("category", "direction", "lookback") if c in view.columns]
        md.append(_df_to_md(view[cols]))
        disabled = meta.get("disabled_factors") or []
        if disabled:
            md.append(
                f"\n- **未启用**（无数据源，未参与计算与合成）：{', '.join(disabled)}。"
            )
    if isinstance(cov, pd.DataFrame):
        md.append("\n### 原始可用性覆盖（填零之前，均值）\n")
        md.append(_df_to_md(cov))

    md.append("\n## 二、单因子评估（全样本，非 OOS）\n")
    if per_factor:
        rows = {n: r["summary"] for n, r in per_factor.items()}
        sm = pd.DataFrame(rows).T
        cols = [
            c
            for c in ("ic_mean", "icir", "t_hac", "p_hac", "ic_win_rate", "n_ic_obs")
            if c in sm.columns
        ]
        md.append(_df_to_md(sm[cols]))
    if isinstance(ev.get("fdr"), pd.DataFrame):
        md.append("\n### 多重检验（BH-FDR 与 |t|>3 硬门槛）\n")
        md.append(_df_to_md(ev["fdr"]))
    if isinstance(results.get("correlation"), pd.DataFrame):
        md.append("\n### 因子相关性\n")
        md.append(_df_to_md(results["correlation"]))
        md.append("\n![correlation](correlation.png)")
    if isinstance(inc, pd.DataFrame):
        md.append("\n### 增量 IC（对其他因子正交化）\n")
        md.append(_df_to_md(inc))
    if per_factor:
        md.append("\n![quantile_nav](quantile_nav.png)\n\n![ic_decay](ic_decay.png)")
        st = []
        for n, r in per_factor.items():
            reg = r["stability"].get("regime")
            if isinstance(reg, pd.DataFrame) and len(reg):
                vals = {
                    k: f"{v['ic_mean']:.3f}" for k, v in reg.to_dict("index").items()
                }
                st.append(f"- {n}: {vals}")
        if st:
            md.append("\n### 行情稳定性（IC 均值：牛/熊/震荡）\n")
            md.extend(st)

    md.append(f"\n## 三、模型滚动合成比较（{len(results.get('models', {}))} 个模型）\n")
    if isinstance(results.get("model_comparison"), pd.DataFrame):
        md.append(_df_to_md(results["model_comparison"]))
        md.append(
            "\n![model_comparison](model_comparison.png)\n\n![ic_series](ic_series.png)"
        )
    if isinstance(results.get("segment_metrics"), pd.DataFrame):
        md.append("\n### 分段指标（训练 / 验证 / 样本外 OOS —— 严禁混读）\n")
        md.append(_df_to_md(results["segment_metrics"]))
        md.append(
            "\n- 说明：equal 无参数训练；icir/FM/ML 的 OOS 段得分只使用该段"
            "内每个决策日前已成熟的数据（滚动纪律）；全样本列另行标注。"
        )
    mdiag = results.get("model_diagnostics", {})
    ml = mdiag.get("lightgbm", {})
    if ml:
        md.append("\n### LightGBM 诊断（真实训练与验证）\n")
        md.append(
            f"- ml_trained 调仓日：{ml.get('n_trained')} / {ml.get('n_calls')}；"
            f"降级日：{ml.get('n_degraded')}（原因：{ml.get('degrade_reasons')}）"
        )
        md.append(f"- 验证集日频 RankIC 均值：{ml.get('mean_val_daily_ic')}")
        md.append(
            "- 验证方式：按日期分组的 Purged K-Fold + 验证后 Embargo；"
            "每折仅使用当前决策时已成熟历史。每个决策日的折样本、时间范围和IC"
            "保存于 data/model_diagnostics.json 的 cv_history。"
            "这些历史折外诊断不是交易样本外收益；最终预测模型使用全部合格成熟历史。"
        )
        md.append(f"- TreeSHAP（pred_contrib）平均绝对贡献：{ml.get('shap_mean')}")
        md.append("\n![shap](shap.png)")

    md.append("\n## 四、组合回测（全样本）与 baseline 对照\n")
    if bt_summary:
        rows = {}
        for k, v in bt_summary.items():
            m = v.get("metrics", {}) or {}
            rows[k] = {
                kk: m.get(kk)
                for kk in (
                    "ann_return",
                    "sharpe",
                    "max_drawdown",
                    "turnover_ann",
                    "btc_beta",
                    "ann_vol",
                    "calmar",
                )
                if kk in m
            }
        if rows:
            md.append(_df_to_md(pd.DataFrame(rows).T))
            md.append(
                "\n- 上表为**全样本（2023-2025）**，不是 OOS；OOS 见“分段业绩”。"
                "`baseline__*` 是不受参与率/换手约束的对照，其成本与换手不可成交，"
                "不能作为容量或收益结论。"
            )
        for k, v in bt_summary.items():
            if v.get("status") and v["status"] != "ok":
                md.append(f"- **{k}**: status={v['status']}")
        if "backtest_nav.png" in figures:
            md.append("\n![backtest_nav](backtest_nav.png)")
    else:
        md.append(
            "\n*回测层（risk/optimize/backtest）尚未就绪或运行失败，"
            "见 data/pipeline_errors.json；结果待执行层接入后补全。*"
        )

    md.append("\n## 五、场景敏感性（全样本 vs 2025 OOS）\n")
    scen_df = results.get("scenarios")
    scen_oos = results.get("scenarios_oos")
    if isinstance(scen_df, pd.DataFrame) and len(scen_df):
        md.append("### 全样本（2023-2025）\n")
        md.append(_df_to_md(scen_df))
        if isinstance(scen_oos, pd.DataFrame) and len(scen_oos):
            md.append("\n### 2025 OOS（仅 2025-01-01 起的净值切片）\n")
            md.append(_df_to_md(scen_oos))
        else:
            md.append(
                "\n- **各场景的 2025 OOS 指标尚未计算**：现有产物只保存了 "
                "base/baseline 的逐日账本；敏感性/容量/压力变体需定向重跑后补，"
                "在此之前不得把全样本场景数字当作 OOS。"
            )
        if "scenarios.png" in figures:
            md.append("\n![scenarios](scenarios.png)")
        md.append(
            f"\n- 敏感性场景主模型：{meta.get('sensitivity_method')}；"
            "容量/成本/延迟/币池/压力各变体均为独立完整重跑（全样本）。"
        )
        md.append(
            "- 压力窗口为**类比冲击情景**（在价格路径上施加参数化冲击），"
            "不是 2020-03/2021-05/2022-05/2022-11 真实历史回放。"
        )
    else:
        md.append("\n*场景敏感性依赖回测层；待执行层就绪后补全。*")

    zero = results.get("zero_recovery") or {}
    if zero.get("n_settlements") is not None:
        md.append("\n### 零回收场景（同一信号与成本，真实引擎重跑）\n")
        base_oos = zero.get("base_oos_return")
        zero_oos = zero.get("zero_oos_return")
        delta = zero.get("oos_delta")
        md.append(
            f"- 结算笔数：{zero.get('n_settlements')}；"
            f"base 2025 OOS：{base_oos}；zero 2025 OOS：{zero_oos}；"
            f"OOS 差额：{delta}"
        )
        md.append(f"- 结算假设：{zero.get('assumption')}")
        rows = zero.get("settlements") or []
        if rows:
            md.append(
                _df_to_md(
                    pd.DataFrame(rows).set_index("symbol")
                    if all("symbol" in row for row in rows)
                    else pd.DataFrame(rows)
                )
            )

    if results.get("pipeline_errors"):
        md.append("\n## 六、运行错误记录\n")
        for e in results["pipeline_errors"]:
            md.append(f"- {e}")

    md.append("\n## 产物清单\n")
    md.append("- Markdown/HTML：report.md / report.html")
    md.append(
        "- 机器可读：data/*.csv、data/*.json（含 resolved_config、"
        "meta（seed/依赖版本）、model_diagnostics、backtest_summary）"
    )
    md.append(f"- 图：{figures}")

    md_text = "\n".join(md)
    (out / "report.md").write_text(md_text, encoding="utf-8")
    written["report.md"] = str(out / "report.md")

    html = _md_to_html(md_text, out / "figures")
    html_doc = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<title>crypto-factor-lab 研究报告</title>
<style>body{{font-family:system-ui,'Microsoft YaHei',sans-serif;max-width:1000px;
margin:24px auto;line-height:1.6;color:#222}} table{{border-collapse:collapse;
margin:12px 0;font-size:13px}} th,td{{border:1px solid #bbb;padding:4px 8px}}
h1,h2,h3{{color:#1a3c6e}} .warn{{background:#fff3cd;padding:10px;border-radius:6px}}
</style></head><body>{html}</body></html>"""
    (out / "report.html").write_text(html_doc, encoding="utf-8")
    written["report.html"] = str(out / "report.html")
    return written
