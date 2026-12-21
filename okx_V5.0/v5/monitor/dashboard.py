"""构建可双击查看的单文件离线看板。无网络、写单、恢复或通知路径。"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import secrets
from tempfile import NamedTemporaryFile

from .dashboard_common import esc, icon, when
from .dashboard_overview import chart_data, overview, run_heading
from .dashboard_tables import audit_view, decision_view, events_view, ledger_view

ASSETS = Path(__file__).parent
MARKER = "<!doctype html>\n<!-- OKX V5 OFFLINE MONITOR -->"
TABS = (
    ("overview", "概览", "概览"),
    ("decisions", "决策记录", "决策"),
    ("ledger", "成交与账本", "账本"),
    ("events", "事件追踪", "事件"),
    ("audit", "监控与来源", "监控"),
)
LOGO = """<svg aria-hidden="true" viewBox="0 0 34 34" width="34" height="34">
<rect x="0.5" y="0.5" width="33" height="33" rx="9" fill="#193936" stroke="#2a5850"/>
<path stroke="#75e0c0" stroke-width="1.5" d="M10 12v15M17 6v20M24 9v13"/>
<path fill="#75e0c0" d="M8 15h4v8H8zM15 10h4v10h-4zM22 13h4v6h-4z"/></svg>"""


def _json_script(data):
    return (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _head(nonce):
    css = (ASSETS / "dashboard.css").read_text(encoding="utf8")
    return f"""{MARKER}
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; object-src 'none'; frame-src 'none'; connect-src 'none'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<title>交易回放台 · OKX v5.0</title>
<style nonce="{nonce}">{css}</style>
</head><body>"""


def render_dashboard(model, *, generated_at=None):
    """仅接受 M09 核验过的脱敏模型。证据文本不能成为活动标记或路径。"""
    nonce = secrets.token_urlsafe(24)
    generated_at = generated_at or datetime.now(UTC).isoformat(timespec="seconds")
    series = chart_data(model)
    views = (
        overview(model, series),
        decision_view(model),
        ledger_view(model),
        events_view(model),
        audit_view(model, generated_at),
    )
    tabs = "".join(
        f'<button type="button" role="tab" id="tab-{name}" aria-label="{title}" aria-controls="{name}" aria-selected="{"true" if i == 0 else "false"}" tabindex="{0 if i == 0 else -1}" data-go="{name}">{icon(name)}<span class="tab-full">{title}</span><span class="tab-short" aria-hidden="true">{short}</span></button>'
        for i, (name, title, short) in enumerate(TABS)
    )
    panels = "".join(
        f'<div role="tabpanel" tabindex="0" id="{name}" aria-labelledby="tab-{name}" class="view"{"" if i == 0 else " hidden"}>{views[i]}</div>'
        for i, (name, _, _) in enumerate(TABS)
    )
    summary = model["summary"]
    version = esc(summary.get("version"))
    chart_script = _json_script(series)
    java_script = (ASSETS / "dashboard.js").read_text(encoding="utf8")
    return f"""{_head(nonce)}
<header class="top"><div class="shell bar">
  <div class="brand">{LOGO}<strong>交易回放台</strong><span>v{version}</span></div>
  <nav role="tablist" aria-label="查看本次运行">{tabs}</nav>
  <div class="local"><i></i> 本地历史模拟 · 非实时</div>
</div></header>
<main class="shell">{run_heading(model)}
  {panels}
</main>
<footer class="shell"><span>{icon("lock")} 只读快照 · 无外部交易或通知权限</span>
<span>生成于 {when(generated_at, "full")} UTC</span></footer>
<script type="application/json" id="plot-data" nonce="{nonce}">{chart_script}</script>
<script nonce="{nonce}">{java_script}</script></body></html>"""


def _invalid_page():
    return (
        _head(secrets.token_urlsafe(24))
        + f"""
<main class="invalid panel">{LOGO}<h1>证据未通过核验</h1>
<p>本次运行未接入看板。请检查同一运行的原始文件、身份和完整性清单。</p>
<p>不展示业务读数，未授予任何交易权限。</p></main></body></html>"""
    )


def _owned_target(target):
    # 仅替换看板自身的派生文件，不覆盖同名的用户文档，也不跟随符号链接。
    if target.is_symlink():
        raise ValueError("看板路径不能为链接")
    if target.exists():
        if not target.is_file() or target.stat().st_nlink != 1:
            raise ValueError("看板路径不是普通文件")
        with target.open("rb") as file:
            if file.read(len(MARKER)) != MARKER.encode():
                raise ValueError("同名文件不是本系统生成的看板")


def _publish(target, contents):
    _owned_target(target)
    with NamedTemporaryFile(
        "w",
        encoding="utf8",
        dir=target.parent,
        suffix=".html.tmp",
        delete=False,
        newline="\n",
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(contents)
        except OSError:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def build_dashboard(directory, *, as_of=None, connected=True):
    """显示相同运行目录的核验结果。错误时撤下旧读数并向命令行报告原因。"""
    from .audit import load_monitor, MonitorError
    from ._evidence import run_path
    from .forms import write_forms

    directory = Path(directory)
    run_path(directory)
    target = directory / "dashboard.html"
    try:
        _owned_target(target)
    except (OSError, ValueError) as error:
        raise MonitorError("看板文件路径冲突，未覆盖原文件") from error
    try:
        model = load_monitor(directory, as_of=as_of, connected=connected)
        write_forms(directory, model)
        contents = render_dashboard(model)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ArithmeticError,
    ) as error:
        if target.exists() and not target.is_symlink():
            try:
                _publish(target, _invalid_page())
            except (OSError, ValueError) as secondary:
                raise MonitorError(
                    "证据未通过核验，无法撤下旧看板，勿使用原读数"
                ) from secondary
        if isinstance(error, MonitorError):
            raise
        raise MonitorError("看板生成失败，未发布业务读数") from error
    try:
        _publish(target, contents)
    except (OSError, ValueError) as error:
        raise MonitorError("不能写入看板，本次读数未发布") from error
    return target
