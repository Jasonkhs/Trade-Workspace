"""V4.2 离线对账与账本（场景 3/4/5/13 的实现与断言）。

本模块只做三件事：

1. 在调用方传入的 SQLite 连接上建 ``v42_`` 前缀新表，绝不写旧 V4 表；旧表只作为
   「旧证据」被读取（摘要、来源归属、资金费交叉核对）。
2. 把本地快照与交易所快照逐项比较（账户模式、杠杆、余额、持仓、保护单覆盖与归属、
   活动/手工订单、未知单、分页水位），把成交/手续费/资金费/余额差异事件按来源幂等
   入账，产出 ``matched`` / ``mismatch`` / ``pending`` 三种状态和差异列表。
3. 差异只登记、不处置：冻结动作由上层根据 ``freeze`` 字段决定，本模块不下单、
   不撤单、不补挂、不解锁。

快照结构（local 与 remote 同构，remote 由交易所读出）::

    {
      "account": {"acct_id_hash", "env", "acct_level", "pos_mode", "margin_mode",
                  "mgn_ccy", "instrument", "contract_multiplier", "leverage"},
      "balances": {"USDT": {"equity", "cash_bal", "avail_bal", "upl", "imr",
                            "opening_equity"(可选), "bridge_continue"(可选)}},
      "positions": [{"inst_id", "pos_side", "pos", "avg_px", "lever", "mgn_mode",
                     "mark_px", "upl"}],
      "algos": [{"algo_id", "algo_cl_ord_id", "inst_id", "side", "pos_side", "sz",
                 "actual_sz", "sl_trigger_px", "sl_trigger_px_type", "state",
                 "reduce_only", "owner", "updated_by", "decision_id",
                 "child_ord_ids": [...], "child_fills": [{"ord_id", "fill_sz"}],
                 "reject_code"}],
      "orders": {"active": [...], "manual": [...]},
      "unknown_orders": [{"cl_ord_id", "inst_id", "side", "sz", "state",
                          "owner", "evidence"}],
      "watermark": {"stream", "cursor", "complete", "stable", "next_cursor",
                    "pages": [{"cursor", "count", "started_at_ms",
                               "ended_at_ms"}],
                    "snapshot_hash", "prev_snapshot_hash"},
    }

资金与数量一律用 ``Decimal`` 计算，跨模块以字符串传递；浮点只在最外层被 ``str()``
一次。账本事件结构::

    {"source", "source_id", "event_type", "asset", "inst_id", "decision_id",
     "amount", "fee", "side", "contracts", "price", "occurred_at_ms",
     "settle_ts_ms", "entry_seq"}

``amount`` 是不含 ``fee`` 的带符号现金流（成交盈亏/资金费/划转/余额差异），``fee``
单独入一条分录，两者都进余额桥接。幂等键为
``来源|来源号|事件类型|资产|分录序号``；同键异值不覆盖，两边原值留在
``v42_ledger_conflict``。

三种状态：

- ``pending``：证据不完整（分页未取完、两次快照不一致、水位不齐、快照缺段），
  此时即使有差异也不下结论，保持待核。
- ``mismatch``：证据完整但存在阻断级差异，需冻结并由上层走人工核验。
- ``matched``：证据完整且无阻断级差异，可交给上层按批准规则继续。

本模块不负责状态机、审批与冻结落地；``freeze`` 只是给上层的请求。
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

__all__ = [
    "SCENARIO_TITLES",
    "Reconciler",
    "exercise",
    "sample_snapshots",
]

# ---------------------------------------------------------------------------
# 常量与契约
# ---------------------------------------------------------------------------

_SEV_BLOCK = "block"
_SEV_RESTRICT = "restrict"
_SEV_INFO = "info"

_STATUS_MATCHED = "matched"
_STATUS_MISMATCH = "mismatch"
_STATUS_PENDING = "pending"

_TOL_MONEY = Decimal("0.00000001")  # 金额比较容差（1e-8 USDT）
_TOL_PRICE = Decimal("0.000001")  # 均价比较容差（1e-6 USDT/BTC）
_LATE_AFTER_MS = 3_600_000  # 晚于结算点 1 小时视为迟到记录

#: 交易所仍在挂着的条件单状态（只有这些状态构成有效保护）
_ALGO_LIVE_STATES = frozenset({"live"})
#: 条件单终态：已触发/已生效/下单失败/已撤销
_ALGO_TERMINAL_STATES = frozenset(
    {"effective", "triggered", "order_failed", "canceled", "cancelled", "rejected"}
)
#: 外部来源：人工或交易所界面产生的动作，不得伪造 decision_id
_EXTERNAL_SOURCES = frozenset({"manual", "external", "operator"})

_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "secret",
        "secret_key",
        "passphrase",
        "password",
        "token",
        "authorization",
        "cookie",
        "account_id",
        "acct_id",
    }
)

#: 旧 V4 证据表（只读白名单）
_LEGACY_TABLES = (
    "positions",
    "orders",
    "algo_orders",
    "unknown_order_intents",
    "safety_latches",
    "decision_checkpoints",
    "demo_risk_days",
    "events",
    "ledger_orders",
    "ledger_fills",
    "ledger_positions",
    "ledger_marks",
    "ledger_funding",
)

#: 差异码 -> (类别, 严重级别)。严重级别 block 才阻断。
_DIFF_CODES = {
    # 账户配置
    "account_identity_mismatch": ("account", _SEV_BLOCK),
    "account_mode_mismatch": ("account", _SEV_BLOCK),
    "margin_mode_mismatch": ("account", _SEV_BLOCK),
    "leverage_mismatch": ("account", _SEV_BLOCK),
    "contract_multiplier_mismatch": ("account", _SEV_BLOCK),
    "instrument_mismatch": ("account", _SEV_BLOCK),
    # 余额
    "balance_mismatch": ("balance", _SEV_BLOCK),
    "balance_asset_missing": ("balance", _SEV_BLOCK),
    "balance_avail_mismatch": ("balance", _SEV_RESTRICT),
    "balance_upl_mismatch": ("balance", _SEV_RESTRICT),
    # 持仓
    "position_size_mismatch": ("position", _SEV_BLOCK),
    "position_side_mismatch": ("position", _SEV_BLOCK),
    "position_missing_remote": ("position", _SEV_BLOCK),
    "position_unknown_remote": ("position", _SEV_BLOCK),
    "position_avg_price_mismatch": ("position", _SEV_RESTRICT),
    "position_leverage_mismatch": ("position", _SEV_RESTRICT),
    "position_margin_mode_mismatch": ("position", _SEV_RESTRICT),
    # 保护单
    "protection_missing": ("protection", _SEV_BLOCK),
    "protection_extra": ("protection", _SEV_BLOCK),
    "protection_size_mismatch": ("protection", _SEV_BLOCK),
    "protection_trigger_mismatch": ("protection", _SEV_BLOCK),
    "protection_trigger_type_mismatch": ("protection", _SEV_BLOCK),
    "protection_direction_mismatch": ("protection", _SEV_BLOCK),
    "protection_reduce_only_missing": ("protection", _SEV_BLOCK),
    "protection_state_changed": ("protection", _SEV_BLOCK),
    "protection_gap": ("protection", _SEV_BLOCK),
    "protection_overlap": ("protection", _SEV_BLOCK),
    "protection_unowned": ("protection", _SEV_BLOCK),
    "protection_trigger_side_invalid": ("protection", _SEV_BLOCK),
    "protection_trigger_unfilled": ("protection", _SEV_BLOCK),
    "protection_rejected": ("protection", _SEV_BLOCK),
    # 订单
    "order_missing_remote": ("order", _SEV_BLOCK),
    "order_extra_remote": ("order", _SEV_BLOCK),
    "order_size_mismatch": ("order", _SEV_BLOCK),
    "order_side_mismatch": ("order", _SEV_BLOCK),
    "order_state_mismatch": ("order", _SEV_BLOCK),
    "order_price_mismatch": ("order", _SEV_RESTRICT),
    "external_order_detected": ("order", _SEV_BLOCK),
    "unknown_order_discovered": ("order", _SEV_BLOCK),
    "unknown_order_cleared": ("order", _SEV_INFO),
    # 账本
    "ledger_event_conflict": ("ledger", _SEV_BLOCK),
    "ledger_conflict_open": ("ledger", _SEV_BLOCK),
    "ledger_position_mismatch": ("ledger", _SEV_BLOCK),
    "ledger_event_unattributed": ("ledger", _SEV_BLOCK),
    "funding_settlement_conflict": ("ledger", _SEV_BLOCK),
    "balance_bridge_mismatch": ("ledger", _SEV_BLOCK),
    "legacy_funding_conflict": ("ledger", _SEV_BLOCK),
}

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS v42_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_batch (
        batch_id TEXT PRIMARY KEY,
        attempt_no INTEGER NOT NULL,
        status TEXT NOT NULL,
        now_ms INTEGER NOT NULL,
        evidence_complete INTEGER NOT NULL,
        pending_reasons TEXT NOT NULL,
        difference_count INTEGER NOT NULL,
        blocking_count INTEGER NOT NULL,
        freeze_required INTEGER NOT NULL,
        freeze_reasons TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        local_cursor TEXT,
        remote_cursor TEXT,
        summary TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_difference (
        fingerprint TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        code TEXT NOT NULL,
        category TEXT NOT NULL,
        object_key TEXT NOT NULL,
        severity TEXT NOT NULL,
        local_value TEXT,
        remote_value TEXT,
        detail TEXT NOT NULL,
        first_seen_at_ms INTEGER NOT NULL,
        last_seen_at_ms INTEGER NOT NULL,
        seen_count INTEGER NOT NULL DEFAULT 1,
        resolved INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS v42_difference_history (
        history_id INTEGER PRIMARY KEY AUTOINCREMENT,
        fingerprint TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        code TEXT NOT NULL,
        local_value TEXT,
        remote_value TEXT,
        detail TEXT NOT NULL,
        seen_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_ledger_event (
        idempotency_key TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        source_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        asset TEXT NOT NULL,
        inst_id TEXT,
        decision_id TEXT,
        amount TEXT NOT NULL,
        fee TEXT NOT NULL,
        side TEXT,
        contracts TEXT,
        price TEXT,
        occurred_at_ms INTEGER,
        settle_ts_ms INTEGER,
        entry_seq TEXT NOT NULL,
        booked INTEGER NOT NULL,
        batch_id TEXT NOT NULL,
        ingested_at_ms INTEGER NOT NULL,
        payload TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_ledger_entry (
        entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT NOT NULL UNIQUE,
        batch_id TEXT NOT NULL,
        source TEXT,
        source_id TEXT,
        event_type TEXT NOT NULL,
        component TEXT NOT NULL,
        asset TEXT NOT NULL,
        inst_id TEXT,
        decision_id TEXT,
        amount TEXT NOT NULL,
        occurred_at_ms INTEGER,
        settle_ts_ms INTEGER,
        created_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_ledger_conflict (
        conflict_id INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT NOT NULL,
        stored_amount TEXT NOT NULL,
        incoming_amount TEXT NOT NULL,
        stored_payload TEXT NOT NULL,
        incoming_payload TEXT NOT NULL,
        batch_id TEXT NOT NULL,
        detected_at_ms INTEGER NOT NULL,
        resolved INTEGER NOT NULL DEFAULT 0,
        resolved_by TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS v42_funding_settlement (
        business_key TEXT PRIMARY KEY,
        inst_id TEXT,
        asset TEXT NOT NULL,
        settle_ts_ms INTEGER,
        amount TEXT NOT NULL,
        source TEXT,
        source_id TEXT,
        first_batch_id TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_ledger_position (
        inst_id TEXT PRIMARY KEY,
        contracts TEXT NOT NULL,
        source TEXT NOT NULL DEFAULT 'fill',
        updated_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_balance_bridge (
        bridge_id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        asset TEXT NOT NULL,
        opening TEXT NOT NULL,
        components TEXT NOT NULL,
        expected TEXT NOT NULL,
        remote_equity TEXT NOT NULL,
        delta TEXT NOT NULL,
        balanced INTEGER NOT NULL,
        created_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_watermark (
        stream TEXT PRIMARY KEY,
        cursor TEXT,
        page_count INTEGER,
        snapshot_hash TEXT,
        stable INTEGER,
        batch_id TEXT,
        updated_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_attribution (
        attribution_id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        object_type TEXT NOT NULL,
        object_id TEXT NOT NULL,
        owner TEXT NOT NULL,
        basis TEXT NOT NULL,
        evidence TEXT NOT NULL,
        recorded_at_ms INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS v42_freeze_request (
        freeze_id TEXT PRIMARY KEY,
        batch_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'requested',
        created_at_ms INTEGER NOT NULL
    )""",
)


# ---------------------------------------------------------------------------
# 基础工具：Decimal、JSON、哈希
# ---------------------------------------------------------------------------


def _dec(value):
    """把入参转成有限 Decimal；非法值直接报错，绝不猜。"""
    if isinstance(value, bool):
        raise ValueError("布尔值不能当作数量或金额")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, float):
        number = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("空字符串不是合法数值")
        try:
            number = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"非法数值: {value!r}") from exc
    else:
        raise ValueError(f"不支持的数值类型: {type(value).__name__}")
    if not number.is_finite():
        raise ValueError(f"数值必须有限: {value!r}")
    return number


def _dec_or_none(value):
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return _dec(value)


def _dec_or_zero(value):
    if value is None:
        return Decimal(0)
    if isinstance(value, str) and not value.strip():
        return Decimal(0)
    return _dec(value)


def _dec_str(value):
    """规范化十进制字符串：不留指数、不留尾零。"""
    number = _dec(value)
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _same(left, right, tolerance=_TOL_MONEY):
    return abs(_dec(left) - _dec(right)) <= tolerance


def _json_default(value):
    if isinstance(value, Decimal):
        return _dec_str(value)
    return str(value)


def _canonical_json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_json_default,
    )


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _jsonable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return _dec_str(value)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return str(value)


def _loads(text, default=None):
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _required_id(event, field, index):
    value = event.get(field)
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError(f"第{index}个账本事件缺少字符串字段 {field}")
    text = str(value).strip()
    if not text:
        raise ValueError(f"第{index}个账本事件字段 {field} 不能为空")
    return text


def _reject_sensitive(value, index):
    """事件里出现凭据字段直接拒绝，避免把密钥写进账本。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).strip().lower() in _SENSITIVE_KEYS:
                raise ValueError(f"第{index}个账本事件包含敏感字段 {key!r}")
            _reject_sensitive(item, index)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_sensitive(item, index)


# ---------------------------------------------------------------------------
# 快照规范化
# ---------------------------------------------------------------------------


def _normalize_orders(raw):
    if isinstance(raw, dict):
        return {
            "active": [
                row for row in _as_list(raw.get("active")) if isinstance(row, dict)
            ],
            "manual": [
                row for row in _as_list(raw.get("manual")) if isinstance(row, dict)
            ],
        }
    return {
        "active": [row for row in _as_list(raw) if isinstance(row, dict)],
        "manual": [],
    }


def _normalize_snapshot(raw, role):
    if not isinstance(raw, dict):
        raise ValueError(f"{role} 快照必须是 dict，收到 {type(raw).__name__}")
    algos = raw.get("algos")
    if algos is None:
        algos = raw.get("protective_orders")
    positions = raw.get("positions")
    if positions is None:
        positions = raw.get("pos")
    unknown = raw.get("unknown_orders")
    aliases = {
        "algos": ("algos", "protective_orders"),
        "positions": ("positions", "pos"),
    }
    present = []
    for name in (
        "account",
        "balances",
        "positions",
        "algos",
        "orders",
        "unknown_orders",
        "watermark",
    ):
        if any(raw.get(alias) is not None for alias in aliases.get(name, (name,))):
            present.append(name)
    return {
        "account": dict(_as_dict(raw.get("account"))),
        "balances": dict(_as_dict(raw.get("balances"))),
        "positions": [row for row in _as_list(positions) if isinstance(row, dict)],
        "algos": [row for row in _as_list(algos) if isinstance(row, dict)],
        "orders": _normalize_orders(raw.get("orders")),
        "unknown_orders": [row for row in _as_list(unknown) if isinstance(row, dict)],
        "watermark": dict(_as_dict(raw.get("watermark"))),
        "_present": tuple(sorted(present)),
    }


def _position_side(pos, side):
    side_text = str(side or "").strip().lower()
    if side_text in ("long", "short"):
        return side_text
    return "long" if pos > 0 else "short"


def _group_positions(snapshot):
    """按合约分组，组内按方向分格；数量为 0 的行视为平仓，不参与比较。"""
    grouped = {}
    for row in snapshot["positions"]:
        inst = str(row.get("inst_id") or "").strip()
        if not inst:
            continue
        pos = _dec_or_zero(row.get("pos"))
        if pos == 0:
            continue
        side = _position_side(pos, row.get("pos_side"))
        grouped.setdefault(inst, {})[side] = {
            "inst_id": inst,
            "pos_side": side,
            "pos": pos,
            "abs": abs(pos),
            "avg_px": _dec_or_none(row.get("avg_px")),
            "lever": str(row.get("lever") or ""),
            "mgn_mode": str(row.get("mgn_mode") or ""),
            "mark_px": _dec_or_none(row.get("mark_px")),
        }
    return grouped


def _net_positions(snapshot):
    """方向有符号净张数：多正空负。"""
    net = {}
    for inst, sides in _group_positions(snapshot).items():
        total = Decimal(0)
        for side, info in sides.items():
            total += info["abs"] if side == "long" else -info["abs"]
        net[inst] = total
    return net


def _position_view(info):
    return {
        "inst_id": info["inst_id"],
        "pos_side": info["pos_side"],
        "pos": _dec_str(info["pos"]),
        "avg_px": _dec_str(info["avg_px"]) if info["avg_px"] is not None else None,
        "lever": info["lever"],
        "mgn_mode": info["mgn_mode"],
        "mark_px": (_dec_str(info["mark_px"]) if info["mark_px"] is not None else None),
    }


def _algo_key(row):
    algo_id = str(row.get("algo_id") or "").strip()
    if algo_id:
        return algo_id
    return str(row.get("algo_cl_ord_id") or "").strip()


def _algo_remaining(row):
    """条件单剩余可覆盖张数 = 委托张数 - 已成交张数。"""
    total = _dec_or_zero(row.get("sz"))
    done = _dec_or_zero(row.get("actual_sz"))
    remaining = total - done
    return remaining if remaining > 0 else Decimal(0)


def _algo_state(row):
    return str(row.get("state") or "").strip().lower()


def _algo_view(row):
    return {
        "algo_id": _algo_key(row),
        "inst_id": str(row.get("inst_id") or ""),
        "side": str(row.get("side") or ""),
        "pos_side": str(row.get("pos_side") or ""),
        "sz": _dec_str(row.get("sz", "0")),
        "actual_sz": _dec_str(row.get("actual_sz", "0")),
        "remaining": _dec_str(_algo_remaining(row)),
        "sl_trigger_px": (
            _dec_str(row.get("sl_trigger_px"))
            if row.get("sl_trigger_px") not in (None, "")
            else None
        ),
        "sl_trigger_px_type": str(row.get("sl_trigger_px_type") or ""),
        "state": str(row.get("state") or ""),
        "reduce_only": bool(row.get("reduce_only")),
        "owner": str(row.get("owner") or ""),
        "updated_by": str(row.get("updated_by") or ""),
        "decision_id": str(row.get("decision_id") or ""),
    }


def _order_key(row):
    cl_ord_id = str(row.get("cl_ord_id") or "").strip()
    if cl_ord_id:
        return cl_ord_id
    return str(row.get("ord_id") or "").strip()


def _order_source(row):
    return str(row.get("source") or row.get("owner") or "").strip().lower()


def _order_view(row):
    return {
        "cl_ord_id": _order_key(row),
        "ord_id": str(row.get("ord_id") or ""),
        "inst_id": str(row.get("inst_id") or ""),
        "side": str(row.get("side") or ""),
        "pos_side": str(row.get("pos_side") or ""),
        "sz": _dec_str(row.get("sz", "0")),
        "px": _dec_str(row["px"]) if row.get("px") not in (None, "") else None,
        "state": str(row.get("state") or ""),
        "reduce_only": bool(row.get("reduce_only")),
        "source": _order_source(row),
    }


def _orders_by_id(snapshot):
    rows = {}
    for bucket in ("active", "manual"):
        for row in snapshot["orders"][bucket]:
            key = _order_key(row)
            if key and key not in rows:
                rows[key] = row
    return rows


def _order_filled(row):
    for field in ("acc_fill_sz", "filled_sz", "fill_sz"):
        value = row.get(field)
        if value not in (None, ""):
            return _dec_or_zero(value)
    return Decimal(0)


def _child_fills(algo, orders):
    """条件单子单成交张数：优先取条件单自带明细，再查订单表。"""
    total = Decimal(0)
    for item in _as_list(algo.get("child_fills")):
        if isinstance(item, dict):
            total += _dec_or_zero(item.get("fill_sz", "0"))
    for child in _as_list(algo.get("child_ord_ids")):
        row = orders.get(str(child))
        if row is not None:
            total += _order_filled(row)
    return total


# ---------------------------------------------------------------------------
# 旧 V4 证据：只读
# ---------------------------------------------------------------------------


def _table_exists(db, name):
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _table_columns(db, name):
    try:
        return {str(row[1]) for row in db.execute(f"PRAGMA table_info({name})")}
    except sqlite3.Error:
        return set()


def _legacy_scan(db):
    """读取旧 V4 表的行数并计算摘要，只读不写。"""
    digest = hashlib.sha256()
    counts = {}
    present = False
    for name in _LEGACY_TABLES:
        if not _table_exists(db, name):
            continue
        present = True
        try:
            rows = db.execute(f"SELECT * FROM {name}").fetchall()
        except sqlite3.Error:
            rows = []
        counts[name] = len(rows)
        lines = sorted(
            json.dumps([str(cell) for cell in row], ensure_ascii=False) for row in rows
        )
        digest.update(name.encode("utf-8"))
        digest.update(_sha256("\n".join(lines)).encode("utf-8"))
    return {"present": present, "tables": counts, "digest": digest.hexdigest()}


def _legacy_has_order(db, key):
    """旧订单/条件单表是否已有该编号（用于外部订单归属）。"""
    if not key:
        return False
    for table, columns in (
        ("orders", ("client_order_id", "cl_ord_id")),
        ("algo_orders", ("algo_id", "algo_cl_ord_id")),
    ):
        if not _table_exists(db, table):
            continue
        existing = _table_columns(db, table)
        for column in columns:
            if column not in existing:
                continue
            row = db.execute(
                f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (key,)
            ).fetchone()
            if row is not None:
                return True
    return False


def _legacy_funding_amount(db, inst_id, settle_ts_ms):
    """将 V4 同一结算点的全部资金费成本换算成现金流，支出为负。"""
    if not _table_exists(db, "ledger_funding"):
        return None
    columns = _table_columns(db, "ledger_funding")
    if not {"amount_usdt", "applied_at_ms"} <= columns:
        return None
    if "instrument" in columns and inst_id:
        rows = db.execute(
            "SELECT amount_usdt FROM ledger_funding WHERE instrument=? "
            "AND applied_at_ms=?",
            (inst_id, settle_ts_ms),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT amount_usdt FROM ledger_funding WHERE applied_at_ms=?",
            (settle_ts_ms,),
        ).fetchall()
    if not rows:
        return None
    return -sum(_dec(cost) for (cost,) in rows)


def _derived_positions(db):
    """账本推导出的净持仓（按合约）。"""
    rows = db.execute(
        "SELECT inst_id, contracts FROM v42_ledger_position ORDER BY inst_id"
    ).fetchall()
    return {str(inst): _dec_str(value) for inst, value in rows}


# ---------------------------------------------------------------------------
# 账本事件
# ---------------------------------------------------------------------------


def _is_late(event):
    settle = event.get("settle_ts_ms")
    occurred = event.get("occurred_at_ms")
    if not _is_int(settle) or not _is_int(occurred):
        return False
    return occurred > settle + _LATE_AFTER_MS


def _normalize_event(raw, index):
    if not isinstance(raw, dict):
        raise ValueError(f"第{index}个账本事件不是 dict")
    _reject_sensitive(raw, index)

    source = _required_id(raw, "source", index)
    source_id = _required_id(raw, "source_id", index)
    event_type = _required_id(raw, "event_type", index)
    asset = str(raw.get("asset") or "USDT").strip() or "USDT"
    entry_seq = str(raw.get("entry_seq") or "0").strip() or "0"
    amount = _dec(raw.get("amount", "0"))
    fee = _dec(raw.get("fee", "0"))
    inst_id = str(raw.get("inst_id") or "").strip()
    decision_raw = raw.get("decision_id")
    decision_id = str(decision_raw).strip() if decision_raw is not None else ""
    side = str(raw.get("side") or "").strip().lower()
    contracts = _dec_or_none(raw.get("contracts"))
    price = _dec_or_none(raw.get("price"))
    occurred_at_ms = raw.get("occurred_at_ms")
    settle_ts_ms = raw.get("settle_ts_ms")
    external = bool(raw.get("external")) or source.strip().lower() in (
        _EXTERNAL_SOURCES
    )

    if occurred_at_ms is not None and not _is_int(occurred_at_ms):
        raise ValueError(f"第{index}个账本事件 occurred_at_ms 必须是整数毫秒")
    if settle_ts_ms is not None and not _is_int(settle_ts_ms):
        raise ValueError(f"第{index}个账本事件 settle_ts_ms 必须是整数毫秒")
    if event_type == "funding" and not _is_int(settle_ts_ms):
        raise ValueError(f"第{index}个账本事件是资金费，必须给 settle_ts_ms")
    if event_type == "fill":
        if side not in ("buy", "sell"):
            raise ValueError(f"第{index}个成交事件 side 必须是 buy/sell")
        if contracts is None or contracts <= 0:
            raise ValueError(f"第{index}个成交事件 contracts 必须为正数")

    event = {
        "source": source,
        "source_id": source_id,
        "event_type": event_type,
        "asset": asset,
        "entry_seq": entry_seq,
        "amount": amount,
        "fee": fee,
        "inst_id": inst_id,
        "decision_id": decision_id,
        "side": side,
        "contracts": contracts,
        "price": price,
        "occurred_at_ms": occurred_at_ms,
        "settle_ts_ms": settle_ts_ms,
        "external": external,
        "idempotency_key": f"{source}|{source_id}|{event_type}|{asset}|{entry_seq}",
        "payload": _jsonable(raw),
    }
    return event


def _event_view(event):
    return {
        "idempotency_key": event["idempotency_key"],
        "source": event["source"],
        "source_id": event["source_id"],
        "event_type": event["event_type"],
        "asset": event["asset"],
        "inst_id": event["inst_id"],
        "decision_id": event["decision_id"],
        "amount": _dec_str(event["amount"]),
        "fee": _dec_str(event["fee"]),
        "settle_ts_ms": event["settle_ts_ms"],
        "occurred_at_ms": event["occurred_at_ms"],
    }


def _component(event_type):
    return {
        "fill": "realized_pnl",
        "pnl": "realized_pnl",
        "fee": "fee",
        "funding": "funding",
        "transfer": "transfer",
        "balance_diff": "balance_diff",
    }.get(event_type, "other")


# ---------------------------------------------------------------------------
# 差异收集
# ---------------------------------------------------------------------------


class _DiffSet:
    """同一批次内的差异集合，按内容指纹去重，原值原样保留。"""

    def __init__(self, batch_id, now_ms):
        self._batch_id = batch_id
        self._now_ms = now_ms
        self._items = {}

    def add(self, code, key, local=None, remote=None, detail=None):
        if code not in _DIFF_CODES:
            raise KeyError(f"未登记的差异码: {code}")
        category, severity = _DIFF_CODES[code]
        local_value = _jsonable(local)
        remote_value = _jsonable(remote)
        detail_value = _jsonable(detail or {})
        fingerprint = _sha256(
            _canonical_json(
                {
                    "batch_id": self._batch_id,
                    "code": code,
                    "key": key,
                    "local": local_value,
                    "remote": remote_value,
                }
            )
        )
        if fingerprint in self._items:
            return
        self._items[fingerprint] = {
            "fingerprint": fingerprint,
            "batch_id": self._batch_id,
            "code": code,
            "category": category,
            "key": key,
            "severity": severity,
            "blocking": severity == _SEV_BLOCK,
            "local": local_value,
            "remote": remote_value,
            "detail": detail_value,
            "detected_at_ms": self._now_ms,
        }

    def as_list(self):
        return sorted(
            self._items.values(),
            key=lambda item: (item["category"], item["code"], item["key"]),
        )

    @property
    def blocking_count(self):
        return sum(1 for item in self._items.values() if item["blocking"])

    def codes(self):
        return sorted({item["code"] for item in self._items.values()})


# ---------------------------------------------------------------------------
# 对账器
# ---------------------------------------------------------------------------


class Reconciler:
    """对账与账本入口。构造时只建 ``v42_`` 前缀表。"""

    def __init__(self, db):
        if not isinstance(db, sqlite3.Connection):
            raise TypeError("Reconciler 需要一个 sqlite3.Connection")
        self._db = db
        self._savepoint_seq = 0
        for statement in _SCHEMA_STATEMENTS:
            db.execute(statement)
        db.execute(
            "INSERT OR IGNORE INTO v42_meta(key, value) VALUES('schema_version','1')"
        )

    # -- 事务 -------------------------------------------------------------
    @contextmanager
    def _savepoint(self):
        """用 SAVEPOINT 包住一批写入，兼容调用方自己的事务。"""
        name = f"v42_reconcile_{self._savepoint_seq}"
        self._savepoint_seq += 1
        self._db.execute(f"SAVEPOINT {name}")
        try:
            yield
        except BaseException:
            self._db.execute(f"ROLLBACK TO SAVEPOINT {name}")
            self._db.execute(f"RELEASE SAVEPOINT {name}")
            raise
        else:
            self._db.execute(f"RELEASE SAVEPOINT {name}")

    # -- 对外入口 ---------------------------------------------------------
    def reconcile(self, local, remote, events, *, batch_id, now_ms):
        """比较两端快照并落账，返回状态、差异与证据。"""
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise ValueError("batch_id 必须是非空字符串")
        if not _is_int(now_ms) or now_ms < 0:
            raise ValueError("now_ms 必须是非负整数毫秒")
        if not isinstance(events, (list, tuple)):
            raise ValueError("events 必须是列表")

        normalized_events = [
            _normalize_event(raw, index) for index, raw in enumerate(events)
        ]

        with self._savepoint():
            local_n = _normalize_snapshot(local, "local")
            remote_n = _normalize_snapshot(remote, "remote")
            legacy = _legacy_scan(self._db)
            attempt_no = self._next_attempt(batch_id)
            diffs = _DiffSet(batch_id, now_ms)

            evidence, watermark = self._check_evidence(local_n, remote_n)
            ledger = self._ingest_events(
                normalized_events, batch_id, now_ms, diffs, local_n
            )
            self._compare_snapshots(local_n, remote_n, diffs)
            bridge = self._balance_bridge(local_n, remote_n, batch_id, now_ms)
            self._compare_ledger(remote_n, ledger, bridge, diffs)
            self._check_open_conflicts(diffs)

            differences = diffs.as_list()
            status = self._status(evidence, diffs)
            freeze = {
                "required": status != _STATUS_MATCHED,
                "reasons": sorted(
                    set(evidence["pending_reasons"])
                    | {item["code"] for item in differences if item["blocking"]}
                ),
            }
            fingerprint = _sha256(
                _canonical_json(
                    {
                        "batch_id": batch_id,
                        "now_ms": now_ms,
                        "local": local_n,
                        "remote": remote_n,
                        "events": [_event_view(event) for event in normalized_events],
                    }
                )
            )
            result = {
                "status": status,
                "batch_id": batch_id,
                "attempt_no": attempt_no,
                "now_ms": now_ms,
                "differences": differences,
                "difference_count": len(differences),
                "blocking_count": diffs.blocking_count,
                "difference_codes": diffs.codes(),
                "evidence": evidence,
                "watermark": watermark,
                "ledger": ledger,
                "bridge": bridge,
                "legacy": legacy,
                "freeze": freeze,
                "actions": [],
                "fingerprint": fingerprint,
            }
            if evidence["complete"]:
                self._advance_watermark(
                    watermark, remote_n["watermark"], batch_id, now_ms
                )
            self._persist_batch(result, status)
            self._persist_differences(differences, now_ms)
            if freeze["required"]:
                self._persist_freeze(batch_id, freeze["reasons"], now_ms)
            return result

    def resolve_ledger_conflicts(self, conflict_ids, *, operator_ref):
        """人工核清后解除冲突锁；只由上层在拿到批准后调用。"""
        if not isinstance(operator_ref, str) or not operator_ref.strip():
            raise ValueError("解除冲突必须给出 operator_ref")
        ids = [int(item) for item in conflict_ids]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cursor = self._db.execute(
            "UPDATE v42_ledger_conflict SET resolved=1, resolved_by=? "
            f"WHERE conflict_id IN ({placeholders}) AND resolved=0",
            [operator_ref.strip()] + ids,
        )
        return cursor.rowcount

    # -- 证据完整性 -------------------------------------------------------
    def _check_evidence(self, local, remote):
        reasons = []
        remote_present = set(remote["_present"])
        local_present = set(local["_present"])
        for section in ("account", "balances", "positions", "algos", "watermark"):
            if section not in remote_present:
                reasons.append(f"remote_{section}_missing")
        if "watermark" not in local_present:
            reasons.append("local_watermark_missing")
        if "account" not in local_present:
            reasons.append("local_account_missing")

        remote_wm = remote["watermark"]
        local_wm = local["watermark"]
        stream = str(remote_wm.get("stream") or "account:positions")
        stored = self._db.execute(
            "SELECT cursor FROM v42_watermark WHERE stream=?", (stream,)
        ).fetchone()
        stored_cursor = (
            str(stored[0]) if stored is not None and stored[0] is not None else None
        )

        if remote_wm.get("complete") is not True:
            reasons.append("remote_pagination_incomplete")
        if remote_wm.get("stable") is not True:
            reasons.append("remote_snapshot_unstable")
        snapshot_hash = str(remote_wm.get("snapshot_hash") or "")
        prev_hash = str(remote_wm.get("prev_snapshot_hash") or "")
        if snapshot_hash and prev_hash and snapshot_hash != prev_hash:
            reasons.append("remote_snapshot_changed_between_reads")
        pages = _as_list(remote_wm.get("pages"))
        if not pages:
            reasons.append("remote_pagination_pages_missing")
        else:
            cursors = [str(page.get("cursor") or "") for page in pages]
            if any(not cursor for cursor in cursors):
                reasons.append("remote_pagination_cursor_missing")
            if len(set(cursors)) != len(cursors):
                reasons.append("remote_pagination_duplicate_cursor")
            counts = [_dec_or_zero(page.get("count")) for page in pages]
            if len(pages) > 1 and any(count <= 0 for count in counts):
                reasons.append("remote_pagination_empty_page")
            end_cursor = str(remote_wm.get("cursor") or "")
            if end_cursor and end_cursor != cursors[-1]:
                reasons.append("remote_watermark_end_cursor_mismatch")
        if str(remote_wm.get("next_cursor") or ""):
            reasons.append("remote_pagination_not_exhausted")

        local_cursor = str(local_wm.get("cursor") or "")
        remote_cursor = str(remote_wm.get("cursor") or "")
        if local_cursor and remote_cursor and local_cursor != remote_cursor:
            reasons.append("watermark_cursor_mismatch")
        if (
            stored_cursor
            and remote_cursor
            and _cursor_less(remote_cursor, stored_cursor)
        ):
            reasons.append("watermark_regressed")

        watermark = {
            "stream": stream,
            "local_cursor": local_cursor or None,
            "remote_cursor": remote_cursor or None,
            "stored_cursor": stored_cursor,
            "page_count": len(pages),
            "advanced": False,
        }
        evidence = {
            "complete": not reasons,
            "pending_reasons": sorted(set(reasons)),
            "checked_sections": sorted(
                name
                for name in (
                    "account",
                    "balances",
                    "positions",
                    "algos",
                    "orders",
                    "unknown_orders",
                )
                if name in remote
            ),
        }
        return evidence, watermark

    # -- 账本写入 ---------------------------------------------------------
    def _next_attempt(self, batch_id):
        row = self._db.execute(
            "SELECT attempt_no FROM v42_batch WHERE batch_id=?", (batch_id,)
        ).fetchone()
        return 1 if row is None else int(row[0]) + 1

    def _insert_event_row(self, event, batch_id, now_ms, booked):
        self._db.execute(
            "INSERT OR IGNORE INTO v42_ledger_event("
            "idempotency_key, source, source_id, event_type, asset, inst_id,"
            " decision_id, amount, fee, side, contracts, price,"
            " occurred_at_ms, settle_ts_ms, entry_seq, booked, batch_id,"
            " ingested_at_ms, payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event["idempotency_key"],
                event["source"],
                event["source_id"],
                event["event_type"],
                event["asset"],
                event["inst_id"],
                event["decision_id"],
                _dec_str(event["amount"]),
                _dec_str(event["fee"]),
                event["side"],
                _dec_str(event["contracts"])
                if event["contracts"] is not None
                else None,
                _dec_str(event["price"]) if event["price"] is not None else None,
                event["occurred_at_ms"],
                event["settle_ts_ms"],
                event["entry_seq"],
                1 if booked else 0,
                batch_id,
                now_ms,
                _canonical_json(event["payload"]),
            ),
        )

    def _insert_entry(self, event, batch_id, now_ms, component, amount, suffix):
        key = event["idempotency_key"] + suffix
        self._db.execute(
            "INSERT OR IGNORE INTO v42_ledger_entry("
            "idempotency_key, batch_id, source, source_id, event_type,"
            " component, asset, inst_id, decision_id, amount, occurred_at_ms,"
            " settle_ts_ms, created_at_ms) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                batch_id,
                event["source"],
                event["source_id"],
                event["event_type"],
                component,
                event["asset"],
                event["inst_id"],
                event["decision_id"],
                _dec_str(amount),
                event["occurred_at_ms"],
                event["settle_ts_ms"],
                now_ms,
            ),
        )

    def _update_position(self, event, now_ms):
        delta = event["contracts"]
        if event["side"] == "sell":
            delta = -delta
        row = self._db.execute(
            "SELECT contracts FROM v42_ledger_position WHERE inst_id=?",
            (event["inst_id"],),
        ).fetchone()
        current = _dec(row[0]) if row is not None else Decimal(0)
        self._db.execute(
            "INSERT INTO v42_ledger_position(inst_id, contracts, source,"
            " updated_at_ms) VALUES(?,?,'fill',?)"
            " ON CONFLICT(inst_id) DO UPDATE SET"
            " contracts=excluded.contracts, source='fill',"
            " updated_at_ms=excluded.updated_at_ms",
            (event["inst_id"], _dec_str(current + delta), now_ms),
        )

    def _record_conflict(self, key, stored, incoming, batch_id, now_ms):
        self._db.execute(
            "INSERT INTO v42_ledger_conflict("
            "idempotency_key, stored_amount, incoming_amount, stored_payload,"
            " incoming_payload, batch_id, detected_at_ms) VALUES(?,?,?,?,?,?,?)",
            (
                key,
                stored["amount"],
                incoming["amount"],
                _canonical_json(stored),
                _canonical_json(incoming),
                batch_id,
                now_ms,
            ),
        )

    def _book_funding(self, event, batch_id, now_ms, diffs, stats):
        business_key = (
            f"funding|{event['inst_id']}|{event['settle_ts_ms']}|{event['asset']}"
        )
        row = self._db.execute(
            "SELECT amount, source_id, first_batch_id FROM v42_funding_settlement"
            " WHERE business_key=?",
            (business_key,),
        ).fetchone()
        incoming = _event_view(event)
        if row is not None:
            if _same(row[0], event["amount"]):
                stats["duplicates_ignored"] += 1
                if _is_late(event) or str(row[2]) != batch_id:
                    stats["late_duplicates_ignored"] += 1
                self._insert_event_row(event, batch_id, now_ms, booked=False)
                return
            stored = {
                "business_key": business_key,
                "amount": _dec_str(row[0]),
                "source_id": str(row[1]),
                "first_batch_id": str(row[2]),
            }
            self._record_conflict(business_key, stored, incoming, batch_id, now_ms)
            diffs.add(
                "funding_settlement_conflict",
                business_key,
                stored,
                incoming,
                {"settle_ts_ms": event["settle_ts_ms"]},
            )
            stats["conflicts"].append(
                {
                    "idempotency_key": business_key,
                    "stored_amount": stored["amount"],
                    "incoming_amount": incoming["amount"],
                }
            )
            self._insert_event_row(event, batch_id, now_ms, booked=False)
            return
        self._db.execute(
            "INSERT INTO v42_funding_settlement("
            "business_key, inst_id, asset, settle_ts_ms, amount, source,"
            " source_id, first_batch_id, created_at_ms) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                business_key,
                event["inst_id"],
                event["asset"],
                event["settle_ts_ms"],
                _dec_str(event["amount"]),
                event["source"],
                event["source_id"],
                batch_id,
                now_ms,
            ),
        )
        self._insert_event_row(event, batch_id, now_ms, booked=True)
        self._insert_entry(event, batch_id, now_ms, "funding", event["amount"], "")
        legacy_amount = _legacy_funding_amount(
            self._db, event["inst_id"], event["settle_ts_ms"]
        )
        if legacy_amount is not None:
            stats["legacy_funding_checked"] += 1
            if not _same(legacy_amount, event["amount"]):
                diffs.add(
                    "legacy_funding_conflict",
                    business_key,
                    {"legacy_amount": _dec_str(legacy_amount)},
                    {"ledger_amount": _dec_str(event["amount"])},
                    {"settle_ts_ms": event["settle_ts_ms"]},
                )

    def _seed_positions(self, local_snapshot, events, now_ms):
        """首次对账的期初仓位基准。

        账本对该合约还没有任何流水、且本批也没有该合约成交事件时，以本地账面
        仓位为期初并标注 ``source='local_seed'``；这样「没有历史流水」不会被误
        报成账实差异，之后各批只按流水推导。一旦出现成交事件，期初基准失效。
        """
        filled = {
            event["inst_id"]
            for event in events
            if event["event_type"] == "fill" and event["inst_id"]
        }
        seeded = {}
        for inst, sides in sorted(_group_positions(local_snapshot).items()):
            if inst in filled:
                continue
            if (
                self._db.execute(
                    "SELECT 1 FROM v42_ledger_position WHERE inst_id=?", (inst,)
                ).fetchone()
                is not None
            ):
                continue
            net = Decimal(0)
            for side, info in sides.items():
                net += info["abs"] if side == "long" else -info["abs"]
            self._db.execute(
                "INSERT INTO v42_ledger_position("
                "inst_id, contracts, source, updated_at_ms) VALUES(?,?,'local_seed',?)",
                (inst, _dec_str(net), now_ms),
            )
            seeded[inst] = _dec_str(net)
        return seeded

    def _ingest_events(self, events, batch_id, now_ms, diffs, local_snapshot):
        before = self._db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0]
        stats = {
            "events": len(events),
            "entries_added": 0,
            "duplicates_ignored": 0,
            "late_duplicates_ignored": 0,
            "funding_booked": 0,
            "legacy_funding_checked": 0,
            "conflicts": [],
            "seeded_positions": self._seed_positions(local_snapshot, events, now_ms),
        }
        for event in events:
            key = event["idempotency_key"]
            row = self._db.execute(
                "SELECT amount, fee, payload FROM v42_ledger_event"
                " WHERE idempotency_key=?",
                (key,),
            ).fetchone()
            if row is not None:
                if _same(row[0], event["amount"]) and _same(row[1], event["fee"]):
                    stats["duplicates_ignored"] += 1
                    if _is_late(event):
                        stats["late_duplicates_ignored"] += 1
                    continue
                stored = {
                    "amount": _dec_str(row[0]),
                    "fee": _dec_str(row[1]),
                    "payload": _loads(row[2], {}),
                }
                incoming = _event_view(event)
                self._record_conflict(key, stored, incoming, batch_id, now_ms)
                diffs.add(
                    "ledger_event_conflict",
                    f"event:{key}",
                    stored,
                    incoming,
                    {"idempotency_key": key},
                )
                stats["conflicts"].append(
                    {
                        "idempotency_key": key,
                        "stored_amount": stored["amount"],
                        "incoming_amount": incoming["amount"],
                    }
                )
                continue

            if not event["decision_id"] and not event["external"]:
                diffs.add(
                    "ledger_event_unattributed",
                    f"event:{key}",
                    {"decision_id": ""},
                    _event_view(event),
                    {"reason": "缺少 decision_id 且未标注外部来源"},
                )

            if event["event_type"] == "funding":
                if not self._db.execute(
                    "SELECT 1 FROM v42_funding_settlement WHERE business_key=?",
                    (
                        f"funding|{event['inst_id']}|{event['settle_ts_ms']}|"
                        f"{event['asset']}",
                    ),
                ).fetchone():
                    stats["funding_booked"] += 1
                self._book_funding(event, batch_id, now_ms, diffs, stats)
                continue

            self._insert_event_row(event, batch_id, now_ms, booked=True)
            self._insert_entry(
                event,
                batch_id,
                now_ms,
                _component(event["event_type"]),
                event["amount"],
                "",
            )
            if event["fee"] != 0:
                self._insert_entry(
                    event, batch_id, now_ms, "fee", -abs(event["fee"]), ":fee"
                )
            if event["event_type"] == "fill":
                self._update_position(event, now_ms)

        after = self._db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0]
        stats["entries_added"] = after - before
        stats["cash_flow"] = self._batch_cash_flow(batch_id)
        stats["funding_settlements"] = self._db.execute(
            "SELECT COUNT(*) FROM v42_funding_settlement"
        ).fetchone()[0]
        stats["funding_total"] = _dec_str(
            self._sum_column("SELECT amount FROM v42_funding_settlement")
        )
        stats["derived_positions"] = self._derived_positions()
        return stats

    def _batch_cash_flow(self, batch_id):
        rows = self._db.execute(
            "SELECT component, amount FROM v42_ledger_entry WHERE batch_id=?",
            (batch_id,),
        ).fetchall()
        totals = {}
        for component, amount in rows:
            totals[component] = totals.get(component, Decimal(0)) + _dec(amount)
        return {key: _dec_str(value) for key, value in sorted(totals.items())}

    def _sum_column(self, sql, params=()):
        rows = self._db.execute(sql, params).fetchall()
        return sum((_dec(row[0]) for row in rows), Decimal(0))

    def _derived_positions(self):
        return _derived_positions(self._db)

    # -- 余额桥接 ---------------------------------------------------------
    def _balance_bridge(self, local, remote, batch_id, now_ms):
        assets = {}
        mismatched = []
        for asset, raw_remote in sorted(remote["balances"].items()):
            remote_row = _as_dict(raw_remote)
            local_row = _as_dict(local["balances"].get(asset))
            opening = _dec_or_none(local_row.get("opening_equity"))
            if opening is None and bool(local_row.get("bridge_continue")):
                previous = self._db.execute(
                    "SELECT remote_equity FROM v42_balance_bridge WHERE asset=?"
                    " ORDER BY bridge_id DESC LIMIT 1",
                    (asset,),
                ).fetchone()
                if previous is not None and previous[0] not in (None, ""):
                    opening = _dec(previous[0])
            if opening is None:
                assets[asset] = {
                    "available": False,
                    "reason": "opening_equity_unknown",
                }
                continue
            rows = self._db.execute(
                "SELECT component, amount FROM v42_ledger_entry"
                " WHERE batch_id=? AND asset=?",
                (batch_id, asset),
            ).fetchall()
            components = {}
            for component, amount in rows:
                components[component] = components.get(component, Decimal(0)) + _dec(
                    amount
                )
            expected = opening + sum(components.values(), Decimal(0))
            remote_equity = _dec_or_none(remote_row.get("equity"))
            if remote_equity is None:
                assets[asset] = {
                    "available": False,
                    "reason": "remote_equity_missing",
                }
                continue
            delta = remote_equity - expected
            balanced = abs(delta) <= _TOL_MONEY
            payload = {
                "opening": _dec_str(opening),
                "components": {
                    key: _dec_str(value) for key, value in sorted(components.items())
                },
                "expected": _dec_str(expected),
                "remote_equity": _dec_str(remote_equity),
                "delta": _dec_str(delta),
                "balanced": balanced,
            }
            self._db.execute(
                "INSERT INTO v42_balance_bridge("
                "batch_id, asset, opening, components, expected, remote_equity,"
                " delta, balanced, created_at_ms) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    batch_id,
                    asset,
                    payload["opening"],
                    _canonical_json(payload["components"]),
                    payload["expected"],
                    payload["remote_equity"],
                    payload["delta"],
                    1 if balanced else 0,
                    now_ms,
                ),
            )
            assets[asset] = dict(payload, available=True)
            if not balanced:
                mismatched.append(asset)
        return {"assets": assets, "mismatched": mismatched}

    # -- 快照比较 ---------------------------------------------------------
    def _persist_batch(self, result, status):
        summary = {
            key: result[key]
            for key in (
                "status",
                "evidence",
                "watermark",
                "ledger",
                "bridge",
                "freeze",
                "difference_codes",
                "difference_count",
                "blocking_count",
            )
        }
        self._db.execute(
            "INSERT INTO v42_batch("
            "batch_id, attempt_no, status, now_ms, evidence_complete,"
            " pending_reasons, difference_count, blocking_count,"
            " freeze_required, freeze_reasons, fingerprint, local_cursor,"
            " remote_cursor, summary, created_at_ms, updated_at_ms)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(batch_id) DO UPDATE SET"
            " attempt_no=excluded.attempt_no, status=excluded.status,"
            " now_ms=excluded.now_ms,"
            " evidence_complete=excluded.evidence_complete,"
            " pending_reasons=excluded.pending_reasons,"
            " difference_count=excluded.difference_count,"
            " blocking_count=excluded.blocking_count,"
            " freeze_required=excluded.freeze_required,"
            " freeze_reasons=excluded.freeze_reasons,"
            " fingerprint=excluded.fingerprint,"
            " local_cursor=excluded.local_cursor,"
            " remote_cursor=excluded.remote_cursor, summary=excluded.summary,"
            " updated_at_ms=excluded.updated_at_ms",
            (
                result["batch_id"],
                result["attempt_no"],
                status,
                result["now_ms"],
                1 if result["evidence"]["complete"] else 0,
                _canonical_json(result["evidence"]["pending_reasons"]),
                result["difference_count"],
                result["blocking_count"],
                1 if result["freeze"]["required"] else 0,
                _canonical_json(result["freeze"]["reasons"]),
                result["fingerprint"],
                result["watermark"]["local_cursor"],
                result["watermark"]["remote_cursor"],
                _canonical_json(summary),
                result["now_ms"],
                result["now_ms"],
            ),
        )

    def _persist_differences(self, differences, now_ms):
        for item in differences:
            self._db.execute(
                "INSERT INTO v42_difference("
                "fingerprint, batch_id, code, category, object_key, severity,"
                " local_value, remote_value, detail, first_seen_at_ms,"
                " last_seen_at_ms, seen_count) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)"
                " ON CONFLICT(fingerprint) DO UPDATE SET"
                " last_seen_at_ms=excluded.last_seen_at_ms,"
                " seen_count=v42_difference.seen_count + 1",
                (
                    item["fingerprint"],
                    item["batch_id"],
                    item["code"],
                    item["category"],
                    item["key"],
                    item["severity"],
                    _canonical_json(item["local"]),
                    _canonical_json(item["remote"]),
                    _canonical_json(item["detail"]),
                    now_ms,
                    now_ms,
                ),
            )
            self._db.execute(
                "INSERT INTO v42_difference_history("
                "fingerprint, batch_id, code, local_value, remote_value,"
                " detail, seen_at_ms) VALUES(?,?,?,?,?,?,?)",
                (
                    item["fingerprint"],
                    item["batch_id"],
                    item["code"],
                    _canonical_json(item["local"]),
                    _canonical_json(item["remote"]),
                    _canonical_json(item["detail"]),
                    now_ms,
                ),
            )
            attribution = str(item["detail"].get("attribution") or "")
            if attribution:
                self._db.execute(
                    "INSERT INTO v42_attribution("
                    "batch_id, object_type, object_id, owner, basis, evidence,"
                    " recorded_at_ms) VALUES(?,?,?,?,?,?,?)",
                    (
                        item["batch_id"],
                        item["category"],
                        item["key"],
                        attribution,
                        str(item["detail"].get("attribution_basis") or ""),
                        _canonical_json(item["detail"]),
                        now_ms,
                    ),
                )

    def _persist_freeze(self, batch_id, reasons, now_ms):
        for reason in reasons:
            freeze_id = _sha256(f"{batch_id}|{reason}")[:32]
            self._db.execute(
                "INSERT OR IGNORE INTO v42_freeze_request("
                "freeze_id, batch_id, reason, status, created_at_ms)"
                " VALUES(?,?,?,'requested',?)",
                (freeze_id, batch_id, reason, now_ms),
            )

    def _advance_watermark(self, watermark, remote_wm, batch_id, now_ms):
        if not watermark["remote_cursor"]:
            return
        self._db.execute(
            "INSERT INTO v42_watermark(stream, cursor, page_count, snapshot_hash,"
            " stable, batch_id, updated_at_ms) VALUES(?,?,?,?,?,?,?)"
            " ON CONFLICT(stream) DO UPDATE SET cursor=excluded.cursor,"
            " page_count=excluded.page_count,"
            " snapshot_hash=excluded.snapshot_hash, stable=excluded.stable,"
            " batch_id=excluded.batch_id, updated_at_ms=excluded.updated_at_ms",
            (
                watermark["stream"],
                watermark["remote_cursor"],
                watermark["page_count"],
                str(remote_wm.get("snapshot_hash") or ""),
                1 if remote_wm.get("stable") is True else 0,
                batch_id,
                now_ms,
            ),
        )
        watermark["advanced"] = True
        watermark["stored_cursor"] = watermark["remote_cursor"]

    def _compare_snapshots(self, local, remote, diffs):
        self._compare_account(local, remote, diffs)
        self._compare_balances(local, remote, diffs)
        manual_orders = _orders_by_id(remote)
        manual_insts = {
            str(row.get("inst_id") or "")
            for row in manual_orders.values()
            if _order_source(row) in _EXTERNAL_SOURCES
        }
        self._compare_positions(local, remote, diffs, {"manual_insts": manual_insts})
        self._compare_protection(local, remote, diffs)
        self._compare_orders(local, remote, diffs)
        self._compare_unknown_orders(local, remote, diffs)

    def _compare_account(self, local, remote, diffs):
        left = local["account"]
        right = remote["account"]
        if not right:
            return
        if str(left.get("acct_id_hash") or "") != str(right.get("acct_id_hash") or ""):
            diffs.add(
                "account_identity_mismatch",
                "account:acct_id_hash",
                left.get("acct_id_hash"),
                right.get("acct_id_hash"),
                {"reason": "账户身份不符，禁止继续自动动作"},
            )
        for field in ("acct_level", "pos_mode"):
            if str(left.get(field) or "") != str(right.get(field) or ""):
                diffs.add(
                    "account_mode_mismatch",
                    f"account:{field}",
                    left.get(field),
                    right.get(field),
                )
        if str(left.get("margin_mode") or "") != str(right.get("margin_mode") or ""):
            diffs.add(
                "margin_mode_mismatch",
                "account:margin_mode",
                left.get("margin_mode"),
                right.get("margin_mode"),
            )
        if not _same(left.get("leverage", "0"), right.get("leverage", "0")):
            diffs.add(
                "leverage_mismatch",
                "account:leverage",
                left.get("leverage"),
                right.get("leverage"),
            )
        if not _same(
            left.get("contract_multiplier", "0"),
            right.get("contract_multiplier", "0"),
        ):
            diffs.add(
                "contract_multiplier_mismatch",
                "account:contract_multiplier",
                left.get("contract_multiplier"),
                right.get("contract_multiplier"),
            )
        if str(left.get("instrument") or "") != str(right.get("instrument") or ""):
            diffs.add(
                "instrument_mismatch",
                "account:instrument",
                left.get("instrument"),
                right.get("instrument"),
            )

    def _compare_balances(self, local, remote, diffs):
        local_balances = local["balances"]
        remote_balances = remote["balances"]
        for asset in sorted(set(local_balances) | set(remote_balances)):
            left = _as_dict(local_balances.get(asset))
            right = _as_dict(remote_balances.get(asset))
            if not left or not right:
                diffs.add(
                    "balance_asset_missing",
                    f"balance:{asset}",
                    left or None,
                    right or None,
                )
                continue
            for field, code in (
                ("equity", "balance_mismatch"),
                ("cash_bal", "balance_mismatch"),
                ("avail_bal", "balance_avail_mismatch"),
                ("upl", "balance_upl_mismatch"),
            ):
                if field not in left and field not in right:
                    continue
                if not _same(left.get(field, "0"), right.get(field, "0")):
                    diffs.add(
                        code,
                        f"balance:{asset}:{field}",
                        {field: left.get(field)},
                        {field: right.get(field)},
                    )

    def _compare_positions(self, local, remote, diffs, context):
        left = _group_positions(local)
        right = _group_positions(remote)
        manual_insts = context.get("manual_insts") or set()
        for inst in sorted(set(left) | set(right)):
            left_rows = left.get(inst, {})
            right_rows = right.get(inst, {})
            if not left_rows and not right_rows:
                continue
            if left_rows and not right_rows:
                for side, info in sorted(left_rows.items()):
                    attribution = "manual" if inst in manual_insts else "external"
                    diffs.add(
                        "position_missing_remote",
                        f"position:{inst}:{side}",
                        _position_view(info),
                        None,
                        {
                            "attribution": attribution,
                            "attribution_basis": (
                                "manual_close_order"
                                if inst in manual_insts
                                else "position_absent_on_exchange"
                            ),
                        },
                    )
                continue
            if right_rows and not left_rows:
                for side, info in sorted(right_rows.items()):
                    diffs.add(
                        "position_unknown_remote",
                        f"position:{inst}:{side}",
                        None,
                        _position_view(info),
                        {
                            "attribution": "external",
                            "attribution_basis": "position_not_in_local",
                        },
                    )
                continue
            if set(left_rows) != set(right_rows):
                diffs.add(
                    "position_side_mismatch",
                    f"position:{inst}",
                    sorted(left_rows),
                    sorted(right_rows),
                    {"attribution": "external"},
                )
            for side in sorted(set(left_rows) & set(right_rows)):
                left_info = left_rows[side]
                right_info = right_rows[side]
                if left_info["abs"] != right_info["abs"]:
                    diffs.add(
                        "position_size_mismatch",
                        f"position:{inst}:{side}",
                        _position_view(left_info),
                        _position_view(right_info),
                        {"attribution": "external"},
                    )
                elif (
                    left_info["avg_px"] is not None
                    and right_info["avg_px"] is not None
                    and not _same(left_info["avg_px"], right_info["avg_px"], _TOL_PRICE)
                ):
                    diffs.add(
                        "position_avg_price_mismatch",
                        f"position:{inst}:{side}",
                        _dec_str(left_info["avg_px"]),
                        _dec_str(right_info["avg_px"]),
                    )
                if left_info["lever"] != right_info["lever"]:
                    diffs.add(
                        "position_leverage_mismatch",
                        f"position:{inst}:{side}",
                        left_info["lever"],
                        right_info["lever"],
                    )
                if left_info["mgn_mode"] != right_info["mgn_mode"]:
                    diffs.add(
                        "position_margin_mode_mismatch",
                        f"position:{inst}:{side}",
                        left_info["mgn_mode"],
                        right_info["mgn_mode"],
                    )

    def _compare_protection(self, local, remote, diffs):
        left = {_algo_key(row): row for row in local["algos"] if _algo_key(row)}
        right = {_algo_key(row): row for row in remote["algos"] if _algo_key(row)}
        orders = _orders_by_id(remote)
        for key in sorted(set(left) | set(right)):
            left_row = left.get(key)
            right_row = right.get(key)
            if left_row is not None and right_row is None:
                diffs.add(
                    "protection_missing",
                    f"algo:{key}",
                    _algo_view(left_row),
                    None,
                    {
                        "attribution": "external",
                        "attribution_basis": "algo_absent_on_exchange",
                    },
                )
                continue
            if right_row is not None and left_row is None:
                attribution = self._attribute_algo(right_row)
                diffs.add(
                    "protection_extra",
                    f"algo:{key}",
                    None,
                    _algo_view(right_row),
                    {
                        "attribution": attribution,
                        "attribution_basis": "algo_not_in_local",
                    },
                )
                continue
            self._compare_algo_fields(key, left_row, right_row, diffs)
        self._check_coverage(remote, right, diffs)
        self._check_algo_outcome(right, orders, diffs)

    def _attribute_algo(self, row):
        owner = str(row.get("owner") or "").strip().lower()
        if owner in ("manual", "operator"):
            return "manual"
        if owner == "system":
            return "system"
        if _legacy_has_order(self._db, _algo_key(row)):
            return "legacy"
        return "external"

    def _compare_algo_fields(self, key, left, right, diffs):
        attribution = self._attribute_algo(right)
        changed_by = str(right.get("updated_by") or "").strip().lower()
        detail = {
            "attribution": attribution,
            "attribution_basis": (
                "remote_updated_by" if changed_by else "remote_owner"
            ),
            "updated_by": changed_by,
        }
        left_view = _algo_view(left)
        right_view = _algo_view(right)
        if not _same(left.get("sz", "0"), right.get("sz", "0")):
            diffs.add(
                "protection_size_mismatch",
                f"algo:{key}",
                left_view["sz"],
                right_view["sz"],
                detail,
            )
        if not _same(left.get("actual_sz", "0"), right.get("actual_sz", "0")):
            diffs.add(
                "protection_size_mismatch",
                f"algo:{key}:actual_sz",
                left_view["actual_sz"],
                right_view["actual_sz"],
                detail,
            )
        left_trigger = left.get("sl_trigger_px")
        right_trigger = right.get("sl_trigger_px")
        if (left_trigger in (None, "")) != (right_trigger in (None, "")):
            diffs.add(
                "protection_trigger_mismatch",
                f"algo:{key}:sl_trigger_px",
                left_trigger,
                right_trigger,
                detail,
            )
        elif left_trigger not in (None, "") and not _same(
            left_trigger, right_trigger, _TOL_PRICE
        ):
            diffs.add(
                "protection_trigger_mismatch",
                f"algo:{key}:sl_trigger_px",
                _dec_str(left_trigger),
                _dec_str(right_trigger),
                detail,
            )
        if str(left.get("sl_trigger_px_type") or "") != str(
            right.get("sl_trigger_px_type") or ""
        ):
            diffs.add(
                "protection_trigger_type_mismatch",
                f"algo:{key}:sl_trigger_px_type",
                left.get("sl_trigger_px_type"),
                right.get("sl_trigger_px_type"),
                detail,
            )
        if (
            str(left.get("side") or "").lower() != str(right.get("side") or "").lower()
            or str(left.get("pos_side") or "").lower()
            != str(right.get("pos_side") or "").lower()
        ):
            diffs.add(
                "protection_direction_mismatch",
                f"algo:{key}:direction",
                {"side": left.get("side"), "pos_side": left.get("pos_side")},
                {"side": right.get("side"), "pos_side": right.get("pos_side")},
                detail,
            )
        if bool(left.get("reduce_only")) != bool(right.get("reduce_only")):
            diffs.add(
                "protection_reduce_only_missing",
                f"algo:{key}:reduce_only",
                bool(left.get("reduce_only")),
                bool(right.get("reduce_only")),
                detail,
            )
        if _algo_state(left) != _algo_state(right):
            diffs.add(
                "protection_state_changed",
                f"algo:{key}:state",
                left.get("state"),
                right.get("state"),
                detail,
            )

    def _check_coverage(self, remote, algos, diffs):
        for key in sorted(algos):
            row = algos[key]
            if _algo_state(row) not in _ALGO_LIVE_STATES:
                continue
            if not bool(row.get("reduce_only")):
                continue
            if str(row.get("owner") or "").strip().lower() in ("", "unknown"):
                diffs.add(
                    "protection_unowned",
                    f"algo:{key}",
                    None,
                    _algo_view(row),
                    {
                        "pos_side": str(row.get("pos_side") or ""),
                        "attribution": "unknown",
                        "attribution_basis": "owner_missing",
                    },
                )
        for inst, sides in sorted(_group_positions(remote).items()):
            for side, info in sorted(sides.items()):
                coverage = self._coverage(info, algos, diffs)
                if coverage["uncovered"] > 0:
                    diffs.add(
                        "protection_gap",
                        f"coverage:{inst}:{side}",
                        _dec_str(coverage["covered"]),
                        _dec_str(coverage["uncovered"]),
                        {
                            "position_abs": _dec_str(info["abs"]),
                            "covered": _dec_str(coverage["covered"]),
                            "uncovered": _dec_str(coverage["uncovered"]),
                            "orders": coverage["orders"],
                            "attribution": "external",
                            "attribution_basis": "protection_shortfall",
                        },
                    )
                if coverage["overlap"] > 0:
                    diffs.add(
                        "protection_overlap",
                        f"coverage:{inst}:{side}",
                        _dec_str(coverage["overlap"]),
                        None,
                        {
                            "position_abs": _dec_str(info["abs"]),
                            "overlap": _dec_str(coverage["overlap"]),
                            "orders": coverage["orders"],
                        },
                    )

    def _coverage(self, position, algos, diffs):
        inst = position["inst_id"]
        side = position["pos_side"]
        remaining = position["abs"]
        mark = position["mark_px"]
        covered = Decimal(0)
        overlap = Decimal(0)
        used = []
        for key in sorted(algos):
            row = algos[key]
            if str(row.get("inst_id") or "") != inst:
                continue
            if _algo_state(row) not in _ALGO_LIVE_STATES:
                continue
            if not bool(row.get("reduce_only")):
                continue
            expected_side = "sell" if side == "long" else "buy"
            if str(row.get("side") or "").strip().lower() != expected_side:
                continue
            algo_side = str(row.get("pos_side") or "").strip().lower()
            if algo_side not in ("", "net", side):
                continue
            trigger = _dec_or_none(row.get("sl_trigger_px"))
            if trigger is not None and mark is not None:
                invalid = (side == "long" and trigger >= mark) or (
                    side == "short" and trigger <= mark
                )
                if invalid:
                    diffs.add(
                        "protection_trigger_side_invalid",
                        f"algo:{key}",
                        _dec_str(trigger),
                        _dec_str(mark),
                        {"pos_side": side, "reason": "触发价方向与持仓方向冲突"},
                    )
                    continue
            quantity = _algo_remaining(row)
            if quantity <= 0:
                continue
            take = min(remaining, quantity)
            remaining -= take
            covered += take
            if quantity > take:
                overlap += quantity - take
            used.append(
                {
                    "algo_id": key,
                    "remaining": _dec_str(quantity),
                    "used": _dec_str(take),
                    "trigger": _dec_str(trigger) if trigger is not None else None,
                }
            )
        return {
            "covered": covered,
            "uncovered": max(Decimal(0), position["abs"] - covered),
            "overlap": overlap,
            "orders": used,
        }

    def _check_algo_outcome(self, algos, orders, diffs):
        for key in sorted(algos):
            row = algos[key]
            state = _algo_state(row)
            if state not in _ALGO_TERMINAL_STATES:
                continue
            if state in ("order_failed", "rejected"):
                diffs.add(
                    "protection_rejected",
                    f"algo:{key}",
                    _algo_view(row),
                    None,
                    {"reject_code": str(row.get("reject_code") or "")},
                )
                continue
            if state in ("effective", "triggered"):
                fills = _child_fills(row, orders)
                if fills <= 0:
                    diffs.add(
                        "protection_trigger_unfilled",
                        f"algo:{key}",
                        _algo_view(row),
                        {"child_fills": "0"},
                        {},
                    )

    def _compare_orders(self, local, remote, diffs):
        left = _orders_by_id(local)
        right = _orders_by_id(remote)
        for key in sorted(set(left) | set(right)):
            left_row = left.get(key)
            right_row = right.get(key)
            if left_row is not None and right_row is None:
                diffs.add(
                    "order_missing_remote",
                    f"order:{key}",
                    _order_view(left_row),
                    None,
                    {
                        "attribution": "external",
                        "attribution_basis": "order_absent_on_exchange",
                    },
                )
                continue
            if right_row is not None and left_row is None:
                source = _order_source(right_row)
                if source in ("manual", "operator"):
                    code = "external_order_detected"
                    attribution = "manual"
                    basis = "remote_order_source"
                elif _legacy_has_order(self._db, key):
                    code = "order_extra_remote"
                    attribution = "legacy"
                    basis = "legacy_order_table"
                else:
                    code = "unknown_order_discovered"
                    attribution = "external"
                    basis = "order_not_in_local"
                diffs.add(
                    code,
                    f"order:{key}",
                    None,
                    _order_view(right_row),
                    {"attribution": attribution, "attribution_basis": basis},
                )
                continue
            left_view = _order_view(left_row)
            right_view = _order_view(right_row)
            detail = {
                "attribution": "external",
                "attribution_basis": "order_field_changed",
            }
            if not _same(left_row.get("sz", "0"), right_row.get("sz", "0")):
                diffs.add(
                    "order_size_mismatch",
                    f"order:{key}:sz",
                    left_view["sz"],
                    right_view["sz"],
                    detail,
                )
            if (
                str(left_row.get("side") or "").lower()
                != str(right_row.get("side") or "").lower()
            ):
                diffs.add(
                    "order_side_mismatch",
                    f"order:{key}:side",
                    left_view["side"],
                    right_view["side"],
                    detail,
                )
            if (
                str(left_row.get("state") or "").lower()
                != str(right_row.get("state") or "").lower()
            ):
                diffs.add(
                    "order_state_mismatch",
                    f"order:{key}:state",
                    left_view["state"],
                    right_view["state"],
                    detail,
                )
            left_px = left_row.get("px")
            right_px = right_row.get("px")
            if left_px not in (None, "") and right_px not in (None, ""):
                if not _same(left_px, right_px, _TOL_PRICE):
                    diffs.add(
                        "order_price_mismatch",
                        f"order:{key}:px",
                        left_view["px"],
                        right_view["px"],
                        detail,
                    )

    def _compare_unknown_orders(self, local, remote, diffs):
        left = {}
        for row in local["unknown_orders"]:
            key = str(row.get("cl_ord_id") or row.get("ord_id") or "")
            if key:
                left[key] = row
        right = {}
        for row in remote["unknown_orders"]:
            key = str(row.get("cl_ord_id") or row.get("ord_id") or "")
            if key:
                right[key] = row
        for key in sorted(set(right) - set(left)):
            diffs.add(
                "unknown_order_discovered",
                f"unknown:{key}",
                None,
                _jsonable(right[key]),
                {
                    "attribution": "external",
                    "attribution_basis": "unknown_order_not_in_local",
                },
            )
        for key in sorted(set(left) - set(right)):
            diffs.add(
                "unknown_order_cleared",
                f"unknown:{key}",
                _jsonable(left[key]),
                None,
                {"attribution": "unknown", "attribution_basis": "resolved_on_exchange"},
            )

    # -- 账实核对 ---------------------------------------------------------
    def _compare_ledger(self, remote, ledger, bridge, diffs):
        derived = {
            key: _dec(value) for key, value in ledger["derived_positions"].items()
        }
        remote_net = _net_positions(remote)
        for inst in sorted(set(derived) | set(remote_net)):
            expected = derived.get(inst, Decimal(0))
            actual = remote_net.get(inst, Decimal(0))
            if abs(expected - actual) > _TOL_MONEY:
                diffs.add(
                    "ledger_position_mismatch",
                    f"ledger:{inst}",
                    _dec_str(expected),
                    _dec_str(actual),
                    {"source": "v42_ledger_entry"},
                )
        for asset in bridge["mismatched"]:
            payload = bridge["assets"][asset]
            diffs.add(
                "balance_bridge_mismatch",
                f"bridge:{asset}",
                {"expected": payload["expected"], "opening": payload["opening"]},
                {"remote_equity": payload["remote_equity"]},
                {"delta": payload["delta"], "components": payload["components"]},
            )

    def _check_open_conflicts(self, diffs):
        rows = self._db.execute(
            "SELECT conflict_id, idempotency_key, stored_amount, incoming_amount"
            " FROM v42_ledger_conflict WHERE resolved=0"
            " ORDER BY conflict_id"
        ).fetchall()
        if not rows:
            return
        for conflict_id, key, stored, incoming in rows:
            diffs.add(
                "ledger_conflict_open",
                f"conflict:{key}:{conflict_id}",
                {"stored_amount": _dec_str(stored)},
                {"incoming_amount": _dec_str(incoming)},
                {
                    "conflict_id": int(conflict_id),
                    "reason": "未核清的入账冲突继续锁定，跨结算不自动解除",
                },
            )

    @staticmethod
    def _status(evidence, diffs):
        if not evidence["complete"]:
            return _STATUS_PENDING
        if diffs.blocking_count:
            return _STATUS_MISMATCH
        return _STATUS_MATCHED


def _cursor_less(left, right):
    """水位比较：先比前缀，再比尾部数字，避免 c-99 > c-100 的字符串陷阱。"""

    def split(text):
        head = text.rstrip("0123456789")
        tail = text[len(head) :]
        return head, (int(tail) if tail else -1)

    left_head, left_tail = split(str(left))
    right_head, right_tail = split(str(right))
    if left_head != right_head:
        return left_head < right_head
    return left_tail < right_tail


# ---------------------------------------------------------------------------
# 合成样本（给上层集成用）
# ---------------------------------------------------------------------------

_INST = "BTC-USDT-SWAP"
_MARK_PX = "47550"
_ENTRY_PX = "47550"
_STOP_PX = "46599"
_SETTLE_1_MS = 1_797_091_200_000  # 2026-12-13 00:00 北京时间
_OPEN_MS = _SETTLE_1_MS - 3_600_000
_SETTLE_2_MS = _SETTLE_1_MS + 28_800_000
_SETTLE_3_MS = _SETTLE_2_MS + 28_800_000
_NOW_MS = _SETTLE_3_MS + 3_600_000

SCENARIO_TITLES = {
    3: "断网期间保护单完全成交/部分成交/触发未成交/拒绝",
    4: "两端快照数量、方向、触发价、触发类型、缺保护与多未知单",
    5: "重复、迟到、跨结算资金费与同号异值冲突",
    13: "人工改保护价、手动平仓、外部挂单的归属与恢复",
}

#: 各场景的账本期初净仓位（离线演练基线）
_BASELINE_POSITION = {3: "0", 4: "0", 5: "1.26", 13: "0"}


def _account(**overrides):
    row = {
        "acct_id_hash": "acct-demo-7f3a",
        "env": "demo",
        "acct_level": "single",
        "pos_mode": "net_mode",
        "margin_mode": "cross",
        "mgn_ccy": "USDT",
        "instrument": _INST,
        "contract_multiplier": "0.01",
        "leverage": "5",
    }
    row.update(overrides)
    return row


def _position(**overrides):
    row = {
        "inst_id": _INST,
        "pos_side": "long",
        "pos": "1.26",
        "avg_px": _ENTRY_PX,
        "lever": "5",
        "mgn_mode": "cross",
        "mark_px": _MARK_PX,
        "upl": "0",
    }
    row.update(overrides)
    return row


def _algo(**overrides):
    row = {
        "algo_id": "algo-stop-1",
        "algo_cl_ord_id": "c-stop-1",
        "inst_id": _INST,
        "side": "sell",
        "pos_side": "long",
        "sz": "1.26",
        "actual_sz": "0",
        "sl_trigger_px": _STOP_PX,
        "sl_trigger_px_type": "mark",
        "state": "live",
        "reduce_only": True,
        "owner": "system",
        "updated_by": "system",
        "decision_id": "dec-open-1",
        "ts_ms": _OPEN_MS,
        "child_ord_ids": [],
        "child_fills": [],
        "reject_code": "",
    }
    row.update(overrides)
    return row


def _watermark(cursor="c-100", **overrides):
    row = {
        "stream": "account:positions",
        "cursor": cursor,
        "complete": True,
        "stable": True,
        "next_cursor": "",
        "pages": [
            {
                "cursor": cursor,
                "count": 1,
                "started_at_ms": _OPEN_MS,
                "ended_at_ms": _OPEN_MS + 5,
            },
        ],
        "snapshot_hash": f"h-{cursor}",
        "prev_snapshot_hash": f"h-{cursor}",
    }
    row.update(overrides)
    return row


def _base_snapshot():
    return {
        "account": _account(),
        "balances": {
            "USDT": {
                "equity": "5000",
                "cash_bal": "5000",
                "avail_bal": "4800",
                "upl": "0",
                "imr": "200",
                "mmr": "20",
            }
        },
        "positions": [_position()],
        "algos": [_algo()],
        "orders": {"active": [], "manual": []},
        "unknown_orders": [],
        "watermark": _watermark(),
    }


def _pair():
    base = _base_snapshot()
    return copy.deepcopy(base), copy.deepcopy(base)


def sample_snapshots():
    """返回一对完全一致的合成快照，供上层做集成联调。

    两端逐项相等，``Reconciler.reconcile`` 应返回 ``matched``；不含任何账户
    标识、密钥或真实成交。
    """
    return _pair()


# ---------------------------------------------------------------------------
# 离线注入与断言：场景 3/4/5/13
# ---------------------------------------------------------------------------


class _Checker:
    """按名称记录断言；失败立刻抛出，避免带病继续。"""

    def __init__(self, scenario):
        self.scenario = scenario
        self.checks = []

    def check(self, name, condition, detail=None):
        passed = bool(condition)
        self.checks.append(
            {
                "name": name,
                "ok": passed,
                "detail": _jsonable(detail),
            }
        )
        if not passed:
            raise AssertionError(f"场景{self.scenario}断言失败: {name} 详情={detail!r}")


def _fill_event(
    source_id,
    side,
    contracts,
    price,
    *,
    fee,
    realized,
    decision_id,
    occurred_at_ms,
    external=False,
):
    return {
        "source": "fills",
        "source_id": source_id,
        "event_type": "fill",
        "asset": "USDT",
        "inst_id": _INST,
        "side": side,
        "contracts": contracts,
        "price": price,
        "amount": realized,
        "fee": fee,
        "decision_id": decision_id,
        "occurred_at_ms": occurred_at_ms,
        "external": external,
    }


def _funding_event(
    source_id, amount, settle_ts_ms, *, occurred_at_ms=None, source="bills"
):
    return {
        "source": source,
        "source_id": source_id,
        "event_type": "funding",
        "asset": "USDT",
        "inst_id": _INST,
        "amount": amount,
        "fee": "0",
        "settle_ts_ms": settle_ts_ms,
        "occurred_at_ms": (
            occurred_at_ms if occurred_at_ms is not None else settle_ts_ms + 1_000
        ),
        "decision_id": "",
        "external": True,
    }


def _batch_evidence(result):
    return {
        "batch_id": result["batch_id"],
        "status": result["status"],
        "attempt_no": result["attempt_no"],
        "difference_count": result["difference_count"],
        "blocking_count": result["blocking_count"],
        "difference_codes": result["difference_codes"],
        "differences": [
            {
                "code": item["code"],
                "key": item["key"],
                "severity": item["severity"],
                "local": item["local"],
                "remote": item["remote"],
                "detail": item["detail"],
            }
            for item in result["differences"]
        ],
        "evidence": result["evidence"],
        "freeze": result["freeze"],
        "fingerprint": result["fingerprint"],
        "ledger": {
            "entries_added": result["ledger"]["entries_added"],
            "duplicates_ignored": result["ledger"]["duplicates_ignored"],
            "late_duplicates_ignored": result["ledger"]["late_duplicates_ignored"],
            "conflicts": result["ledger"]["conflicts"],
            "funding_settlements": result["ledger"]["funding_settlements"],
            "funding_total": result["ledger"]["funding_total"],
            "cash_flow": result["ledger"]["cash_flow"],
            "derived_positions": result["ledger"]["derived_positions"],
        },
    }


def _find(result, code):
    for item in result["differences"]:
        if item["code"] == code:
            return item
    return None


def _expected(result, chk, code, *, status=None):
    if status is not None:
        chk.check(
            f"{result['batch_id']} 状态为 {status}",
            result["status"] == status,
            {
                "status": result["status"],
                "codes": result["difference_codes"],
                "pending": result["evidence"]["pending_reasons"],
            },
        )
    chk.check(
        f"{result['batch_id']} 出现差异 {code}",
        _find(result, code) is not None,
        result["difference_codes"],
    )
    chk.check(
        f"{result['batch_id']} 不新增任何动作",
        result["actions"] == [],
        result["actions"],
    )
    return _find(result, code)


def _seed_legacy_evidence(db):
    """注入 V4 旧证据（仅夹具用）；已有旧库时不动它。"""
    if any(_table_exists(db, name) for name in _LEGACY_TABLES):
        return
    statements = (
        "CREATE TABLE IF NOT EXISTS positions ("
        "position_key TEXT PRIMARY KEY, size REAL NOT NULL)",
        "CREATE TABLE IF NOT EXISTS orders ("
        "client_order_id TEXT PRIMARY KEY, instrument TEXT, side TEXT,"
        " size TEXT, state TEXT)",
        "CREATE TABLE IF NOT EXISTS algo_orders ("
        "algo_id TEXT PRIMARY KEY, instrument TEXT, side TEXT,"
        " position_side TEXT, size TEXT, state TEXT, payload TEXT)",
        "CREATE TABLE IF NOT EXISTS ledger_funding ("
        "instrument TEXT NOT NULL, amount_usdt TEXT NOT NULL,"
        " applied_at_ms INTEGER NOT NULL)",
    )
    for statement in statements:
        db.execute(statement)
    db.execute("INSERT INTO positions VALUES(?,?)", (f"{_INST}:long", 1.26))
    db.execute(
        "INSERT INTO orders VALUES(?,?,?,?,?)",
        ("c-legacy-open-1", _INST, "buy", "1.26", "filled"),
    )
    db.execute(
        "INSERT INTO algo_orders VALUES(?,?,?,?,?,?,?)",
        ("algo-legacy-1", _INST, "sell", "long", "1.26", "live", '{"source":"v4-copy"}'),
    )
    db.execute(
        "INSERT INTO ledger_funding VALUES(?,?,?)",
        (_INST, "0.06", _SETTLE_1_MS),
    )


def _assert_fresh_scenario(db, scenario):
    """同一场景重复执行会保留上一轮期末仓位，直接拒绝而不是给出错误断言。"""
    row = db.execute(
        "SELECT batch_id FROM v42_batch WHERE batch_id LIKE ? LIMIT 1",
        (f"scn{scenario}-%",),
    ).fetchone()
    if row is not None:
        raise RuntimeError(
            f"场景{scenario}已在当前库执行过（批次 {row[0]}）；"
            "请换用新库，避免旧期末仓位污染断言"
        )


def _seed_baseline(db, contracts, now_ms):
    """把账本推导仓位重置到场景期初值（仅离线演练夹具使用）。"""
    db.execute(
        "INSERT INTO v42_ledger_position("
        "inst_id, contracts, source, updated_at_ms)"
        " VALUES(?,?,'scenario_seed',?)"
        " ON CONFLICT(inst_id) DO UPDATE SET contracts=excluded.contracts,"
        " source='scenario_seed', updated_at_ms=excluded.updated_at_ms",
        (_INST, contracts, now_ms),
    )


def exercise(db, scenario):
    """对指定场景做完整离线注入并断言，返回脱敏证据。

    只支持 3、4、5、13。所有读写都落在传入的 db 上；旧 V4 表只读，前后摘要
    必须一致。每个场景要求 ``v42_*`` 账本尚未执行过本场景：同一库重复执行
    会保留上一轮期末仓位，因此直接抛 ``RuntimeError``，请换新库。任何断言
    失败抛 ``AssertionError``，不返回半成品。
    """
    if not isinstance(db, sqlite3.Connection):
        raise TypeError("exercise 需要一个 sqlite3.Connection")
    if scenario not in SCENARIO_TITLES:
        raise ValueError("仅支持场景 3、4、5、13")

    _seed_legacy_evidence(db)
    legacy_before = _legacy_scan(db)
    reconciler = Reconciler(db)
    _assert_fresh_scenario(db, scenario)
    _seed_baseline(db, _BASELINE_POSITION[scenario], _NOW_MS)
    chk = _Checker(scenario)

    if scenario == 3:
        batches = _exercise_3(reconciler, db, chk)
    elif scenario == 4:
        batches = _exercise_4(reconciler, db, chk)
    elif scenario == 5:
        batches = _exercise_5(reconciler, db, chk)
    else:
        batches = _exercise_13(reconciler, db, chk)

    legacy_after = _legacy_scan(db)
    chk.check(
        "旧 V4 表未被写入（前后摘要一致）",
        legacy_before["digest"] == legacy_after["digest"],
        {"before": legacy_before["digest"], "after": legacy_after["digest"]},
    )
    chk.check(
        "本场景所有批次都给出了三态之一",
        all(
            item["status"] in (_STATUS_MATCHED, _STATUS_MISMATCH, _STATUS_PENDING)
            for item in batches
        ),
        [item["status"] for item in batches],
    )
    chk.check(
        "本场景没有产生任何交易动作",
        all(item["actions"] == [] for item in batches),
        [item["actions"] for item in batches],
    )

    evidence = {
        "scenario": scenario,
        "title": SCENARIO_TITLES[scenario],
        "ok": True,
        "checks": chk.checks,
        "batches": [_batch_evidence(item) for item in batches],
        "ledger_state": _ledger_state(db),
        "legacy_readonly": {
            "digest": legacy_before["digest"],
            "tables": legacy_before["tables"],
            "unchanged": legacy_before["digest"] == legacy_after["digest"],
        },
        "generated_at_ms": _NOW_MS,
    }
    _canonical_json(evidence)  # 必须可 JSON 序列化
    return evidence


def _ledger_state(db):
    settlements = db.execute(
        "SELECT business_key, amount, settle_ts_ms"
        " FROM v42_funding_settlement ORDER BY settle_ts_ms"
    ).fetchall()
    funding_total = sum((_dec(row[1]) for row in settlements), Decimal(0))
    open_conflicts = db.execute(
        "SELECT COUNT(*) FROM v42_ledger_conflict WHERE resolved=0"
    ).fetchone()[0]
    return {
        "entries": db.execute("SELECT COUNT(*) FROM v42_ledger_entry").fetchone()[0],
        "difference_rows": db.execute("SELECT COUNT(*) FROM v42_difference").fetchone()[
            0
        ],
        "funding_settlements": [
            {"business_key": row[0], "amount": _dec_str(row[1])} for row in settlements
        ],
        "funding_total": _dec_str(funding_total),
        "open_conflicts": int(open_conflicts),
        "derived_positions": _derived_positions(db),
    }


def _fee_total(db, source_id):
    rows = db.execute(
        "SELECT amount FROM v42_ledger_entry WHERE component='fee' AND source_id=?",
        (source_id,),
    ).fetchall()
    return sum((_dec(row[0]) for row in rows), Decimal(0)), len(rows)


def _entry_sum(db, component):
    rows = db.execute(
        "SELECT amount FROM v42_ledger_entry WHERE component=?", (component,)
    ).fetchall()
    return sum((_dec(row[0]) for row in rows), Decimal(0))


def _exercise_3(reconciler, db, chk):
    batches = []

    # 3a 完全成交：原仓 1.26 张止损全额成交，仓位归零，费用只入一次
    local, remote = _pair()
    local["positions"] = []
    remote["positions"] = []
    algo = _algo(
        state="effective",
        actual_sz="1.26",
        child_ord_ids=["ord-child-3a"],
        child_fills=[{"ord_id": "ord-child-3a", "fill_sz": "1.26"}],
    )
    local["algos"] = [copy.deepcopy(algo)]
    remote["algos"] = [copy.deepcopy(algo)]
    local["watermark"] = _watermark("c-301")
    remote["watermark"] = _watermark("c-301")
    events = [
        _fill_event(
            "fill-open-3a",
            "buy",
            "1.26",
            _ENTRY_PX,
            fee="0.299565",
            realized="0",
            decision_id="dec-open-3a",
            occurred_at_ms=_OPEN_MS,
        ),
        _fill_event(
            "fill-close-3a",
            "sell",
            "1.26",
            "46599",
            fee="0.2935737",
            realized="-11.9826",
            decision_id="dec-stop-3a",
            occurred_at_ms=_OPEN_MS + 600_000,
        ),
        _fill_event(
            "fill-close-3a",
            "sell",
            "1.26",
            "46599",
            fee="0.2935737",
            realized="-11.9826",
            decision_id="dec-stop-3a",
            occurred_at_ms=_OPEN_MS + 600_000,
        ),
    ]
    result = reconciler.reconcile(
        local, remote, events, batch_id="scn3-full", now_ms=_OPEN_MS + 700_000
    )
    batches.append(result)
    chk.check(
        "3a 完全成交后状态 matched",
        result["status"] == _STATUS_MATCHED,
        result["difference_codes"],
    )
    chk.check(
        "3a 差异为空", result["difference_count"] == 0, result["difference_codes"]
    )
    chk.check(
        "3a 账本净仓归零",
        result["ledger"]["derived_positions"].get(_INST) == "0",
        result["ledger"]["derived_positions"],
    )
    chk.check(
        "3a 重复成交事件被忽略",
        result["ledger"]["duplicates_ignored"] >= 1,
        result["ledger"]["duplicates_ignored"],
    )
    fee_sum, fee_rows = _fee_total(db, "fill-close-3a")
    chk.check(
        "3a 平仓费用只入一次",
        fee_rows == 1 and _dec_str(fee_sum) == "-0.2935737",
        {"rows": fee_rows, "sum": _dec_str(fee_sum)},
    )
    chk.check(
        "3a 资金费为零",
        _dec_str(_entry_sum(db, "funding")) == "0",
        _dec_str(_entry_sum(db, "funding")),
    )

    # 3b 部分成交：残仓 0.76 张，剩余保护只覆盖 0.26 张，缺口 0.5 张
    local, remote = _pair()
    local["positions"] = [_position(pos="0.76")]
    remote["positions"] = [_position(pos="0.76")]
    algo = _algo(sz="0.26", actual_sz="0")
    local["algos"] = [copy.deepcopy(algo)]
    remote["algos"] = [copy.deepcopy(algo)]
    local["watermark"] = _watermark("c-302")
    remote["watermark"] = _watermark("c-302")
    events = [
        _fill_event(
            "fill-open-3b",
            "buy",
            "1.26",
            _ENTRY_PX,
            fee="0.299565",
            realized="0",
            decision_id="dec-open-3b",
            occurred_at_ms=_OPEN_MS + 1_000_000,
        ),
        _fill_event(
            "fill-close-3b",
            "sell",
            "0.5",
            "46650",
            fee="0.1166250",
            realized="-4.5",
            decision_id="dec-stop-3b",
            occurred_at_ms=_OPEN_MS + 1_600_000,
        ),
    ]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn3-partial",
        now_ms=_OPEN_MS + 1_700_000,
    )
    batches.append(result)
    gap = _expected(result, chk, "protection_gap", status=_STATUS_MISMATCH)
    chk.check("3b 缺口数量为 0.5 张", gap["remote"] == "0.5", gap)
    chk.check(
        "3b 账本残仓 0.76 张",
        result["ledger"]["derived_positions"].get(_INST) == "0.76",
        result["ledger"]["derived_positions"],
    )
    chk.check(
        "3b 账本与交易所仓位一致，无账实差异",
        _find(result, "ledger_position_mismatch") is None,
        result["difference_codes"],
    )

    # 3c 已触发未成交：仓位仍 1.26 张，不得虚记平仓
    local, remote = _pair()
    algo = _algo(
        state="triggered",
        sz="1.26",
        actual_sz="0",
        child_ord_ids=["ord-child-3c"],
        child_fills=[],
    )
    local["algos"] = [copy.deepcopy(algo)]
    remote["algos"] = [copy.deepcopy(algo)]
    local["watermark"] = _watermark("c-303")
    remote["watermark"] = _watermark("c-303")
    events = [
        _fill_event(
            "fill-open-3c",
            "buy",
            "0.5",
            _ENTRY_PX,
            fee="0.1188750",
            realized="0",
            decision_id="dec-open-3c",
            occurred_at_ms=_OPEN_MS + 2_000_000,
        ),
    ]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn3-triggered-unfilled",
        now_ms=_OPEN_MS + 2_100_000,
    )
    batches.append(result)
    _expected(result, chk, "protection_trigger_unfilled", status=_STATUS_MISMATCH)
    chk.check(
        "3c 触发未成交不虚记平仓",
        result["ledger"]["derived_positions"].get(_INST) == "1.26",
        result["ledger"]["derived_positions"],
    )
    chk.check(
        "3c 缺口覆盖整仓 1.26 张",
        _find(result, "protection_gap")["remote"] == "1.26",
        _find(result, "protection_gap"),
    )

    # 3d 拒绝：保护单被交易所拒绝，仓位裸露
    local, remote = _pair()
    algo = _algo(state="order_failed", sz="1.26", actual_sz="0", reject_code="51008")
    local["algos"] = [copy.deepcopy(algo)]
    remote["algos"] = [copy.deepcopy(algo)]
    local["watermark"] = _watermark("c-304")
    remote["watermark"] = _watermark("c-304")
    result = reconciler.reconcile(
        local,
        remote,
        [],
        batch_id="scn3-rejected",
        now_ms=_OPEN_MS + 2_200_000,
    )
    batches.append(result)
    rejected = _expected(result, chk, "protection_rejected", status=_STATUS_MISMATCH)
    chk.check(
        "3d 拒绝原因保留",
        rejected["detail"]["reject_code"] == "51008",
        rejected["detail"],
    )
    chk.check(
        "3d 拒绝后仓位仍为 1.26 张",
        result["ledger"]["derived_positions"].get(_INST) == "1.26",
        result["ledger"]["derived_positions"],
    )
    return batches


def _exercise_4(reconciler, db, chk):
    batches = []
    open_events = [
        _fill_event(
            "fill-open-4",
            "buy",
            "1.26",
            _ENTRY_PX,
            fee="0.299565",
            realized="0",
            decision_id="dec-open-4",
            occurred_at_ms=_OPEN_MS,
        ),
    ]

    def run(batch_id, cursor, mutate):
        local, remote = _pair()
        local["watermark"] = _watermark(cursor)
        remote["watermark"] = _watermark(cursor)
        mutate(remote)
        result = reconciler.reconcile(
            local,
            remote,
            list(open_events),
            batch_id=batch_id,
            now_ms=_NOW_MS + len(batches) * 1_000,
        )
        batches.append(result)
        return result

    # 4a 改数量
    result = run(
        "scn4-size",
        "c-401",
        lambda snap: snap["positions"].__setitem__(0, _position(pos="1.51")),
    )
    diff = _expected(result, chk, "position_size_mismatch", status=_STATUS_MISMATCH)
    chk.check(
        "4a 两端原值都保留",
        diff["local"]["pos"] == "1.26" and diff["remote"]["pos"] == "1.51",
        diff,
    )

    # 4b 改方向
    result = run(
        "scn4-direction",
        "c-402",
        lambda snap: snap["positions"].__setitem__(
            0, _position(pos="-1.26", pos_side="")
        ),
    )
    diff = _expected(result, chk, "position_side_mismatch", status=_STATUS_MISMATCH)
    chk.check(
        "4b 方向差异原值保留",
        diff["local"] == ["long"] and diff["remote"] == ["short"],
        diff,
    )

    # 4c 改触发价
    result = run(
        "scn4-trigger",
        "c-403",
        lambda snap: snap["algos"].__setitem__(0, _algo(sl_trigger_px="47000")),
    )
    diff = _expected(
        result, chk, "protection_trigger_mismatch", status=_STATUS_MISMATCH
    )
    chk.check(
        "4c 触发价两端原值保留",
        diff["local"] == _STOP_PX and diff["remote"] == "47000",
        diff,
    )

    # 4d 改触发类型
    result = run(
        "scn4-trigger-type",
        "c-404",
        lambda snap: snap["algos"].__setitem__(0, _algo(sl_trigger_px_type="last")),
    )
    diff = _expected(
        result, chk, "protection_trigger_type_mismatch", status=_STATUS_MISMATCH
    )
    chk.check(
        "4d 触发类型原值保留",
        diff["local"] == "mark" and diff["remote"] == "last",
        diff,
    )

    # 4e 缺保护
    result = run(
        "scn4-missing-protection", "c-405", lambda snap: snap.__setitem__("algos", [])
    )
    missing = _expected(result, chk, "protection_missing", status=_STATUS_MISMATCH)
    chk.check(
        "4e 本地保护单原值保留，远端为空",
        missing["local"]["algo_id"] == "algo-stop-1" and missing["remote"] is None,
        missing,
    )
    gap = _find(result, "protection_gap")
    chk.check("4e 缺口为整仓 1.26 张", gap is not None and gap["remote"] == "1.26", gap)

    # 4f 多未知单
    def add_unknown(snap):
        snap["unknown_orders"] = [
            {
                "cl_ord_id": "ext-unknown-1",
                "inst_id": _INST,
                "side": "buy",
                "sz": "0.5",
                "state": "live",
                "owner": "unknown",
            },
            {
                "cl_ord_id": "ext-unknown-2",
                "inst_id": _INST,
                "side": "sell",
                "sz": "0.2",
                "state": "live",
                "owner": "unknown",
            },
        ]

    result = run("scn4-unknown-orders", "c-406", add_unknown)
    _expected(result, chk, "unknown_order_discovered", status=_STATUS_MISMATCH)
    unknown_diffs = [
        item
        for item in result["differences"]
        if item["code"] == "unknown_order_discovered"
    ]
    chk.check(
        "4f 两张未知单各自可见",
        len(unknown_diffs) == 2,
        [item["key"] for item in unknown_diffs],
    )
    chk.check(
        "4f 差异里带远端原值",
        all(item["remote"]["cl_ord_id"] for item in unknown_diffs),
        unknown_diffs,
    )
    chk.check(
        "4f 冻结请求交给上层",
        all(item["freeze"]["required"] for item in batches),
        [item["freeze"] for item in batches],
    )
    return batches


def _exercise_5(reconciler, db, chk):
    batches = []

    def snapshot(equity, cursor, *, opening=None, bridge_continue=False):
        local, remote = _pair()
        local["balances"]["USDT"]["equity"] = equity
        remote["balances"]["USDT"]["equity"] = equity
        if opening is not None:
            local["balances"]["USDT"]["opening_equity"] = opening
        if bridge_continue:
            local["balances"]["USDT"]["bridge_continue"] = True
        local["watermark"] = _watermark(cursor)
        remote["watermark"] = _watermark(cursor)
        return local, remote

    # 5a 跨结算第一次：同一账单重复两次，只入一次
    local, remote = snapshot("4999.94", "c-501", opening="5000")
    events = [
        _funding_event("bill-f5-1", "-0.06", _SETTLE_1_MS),
        _funding_event("bill-f5-1", "-0.06", _SETTLE_1_MS),
    ]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn5-settle-1",
        now_ms=_SETTLE_1_MS + 60_000,
    )
    batches.append(result)
    chk.check(
        "5a 结算一次且状态 matched",
        result["status"] == _STATUS_MATCHED
        and result["ledger"]["funding_settlements"] == 1,
        {
            "status": result["status"],
            "settlements": result["ledger"]["funding_settlements"],
            "codes": result["difference_codes"],
        },
    )
    bridge = result["bridge"]["assets"]["USDT"]
    chk.check(
        "5a 余额桥接平衡且差额为零",
        bridge["balanced"] and bridge["delta"] == "0",
        bridge,
    )
    chk.check(
        "5a 重复结算事件被忽略",
        result["ledger"]["duplicates_ignored"] >= 1,
        result["ledger"]["duplicates_ignored"],
    )
    chk.check(
        "5a 旧账本资金费交叉核对生效",
        result["ledger"]["legacy_funding_checked"] >= 1,
        result["ledger"]["legacy_funding_checked"],
    )

    # 5b 跨结算第二次：迟到补录 T1 + 新结算 T2，各只入一次
    local, remote = snapshot("4999.87", "c-502", bridge_continue=True)
    events = [
        _funding_event(
            "bill-f5-1-late",
            "-0.06",
            _SETTLE_1_MS,
            occurred_at_ms=_SETTLE_2_MS + 600_000,
        ),
        _funding_event("bill-f5-2", "-0.07", _SETTLE_2_MS),
    ]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn5-settle-2",
        now_ms=_SETTLE_2_MS + 120_000,
    )
    batches.append(result)
    chk.check(
        "5b 迟到结算不重复入账",
        result["status"] == _STATUS_MATCHED
        and result["ledger"]["late_duplicates_ignored"] >= 1,
        {
            "status": result["status"],
            "late": result["ledger"]["late_duplicates_ignored"],
            "codes": result["difference_codes"],
        },
    )
    chk.check(
        "5b 两次结算累计 -0.13",
        result["ledger"]["funding_total"] == "-0.13",
        result["ledger"]["funding_total"],
    )
    bridge = result["bridge"]["assets"]["USDT"]
    chk.check(
        "5b 桥接以上一批期末为起点并平衡",
        bridge["opening"] == "4999.94" and bridge["balanced"],
        bridge,
    )

    # 5c 同号异值：同一来源号金额不同，两边保留并锁定
    local, remote = snapshot("4999.87", "c-503", bridge_continue=True)
    events = [_funding_event("bill-f5-1", "-0.99", _SETTLE_1_MS)]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn5-conflict",
        now_ms=_SETTLE_2_MS + 1_000_000,
    )
    batches.append(result)
    conflict = _expected(result, chk, "ledger_event_conflict", status=_STATUS_MISMATCH)
    chk.check(
        "5c 冲突保留两边金额",
        conflict["local"]["amount"] == "-0.06"
        and conflict["remote"]["amount"] == "-0.99",
        conflict,
    )
    row = db.execute(
        "SELECT stored_amount, incoming_amount, stored_payload,"
        " incoming_payload FROM v42_ledger_conflict"
        " WHERE idempotency_key=? ORDER BY conflict_id DESC LIMIT 1",
        ("bills|bill-f5-1|funding|USDT|0",),
    ).fetchone()
    chk.check(
        "5c 冲突表存下两边原始负载",
        row is not None
        and row[0] == "-0.06"
        and row[1] == "-0.99"
        and _loads(row[2])
        and _loads(row[3]),
        row,
    )
    chk.check(
        "5c 冲突不新增结算",
        result["ledger"]["funding_settlements"] == 2
        and result["ledger"]["funding_total"] == "-0.13",
        {
            "settlements": result["ledger"]["funding_settlements"],
            "total": result["ledger"]["funding_total"],
        },
    )
    chk.check(
        "5c 差异已登记待人工", result["freeze"]["required"] is True, result["freeze"]
    )

    # 5d 冻结跨结算：未核清冲突持续锁定，新结算仍照常入账
    local, remote = snapshot("4999.82", "c-504", bridge_continue=True)
    events = [_funding_event("bill-f5-3", "-0.05", _SETTLE_3_MS)]
    result = reconciler.reconcile(
        local,
        remote,
        events,
        batch_id="scn5-next-settle",
        now_ms=_SETTLE_3_MS + 60_000,
    )
    batches.append(result)
    open_diff = _expected(result, chk, "ledger_conflict_open", status=_STATUS_MISMATCH)
    chk.check(
        "5d 冲突号在差异里可查",
        open_diff["detail"]["conflict_id"] >= 1,
        open_diff["detail"],
    )
    chk.check(
        "5d 新结算入账一次，累计 -0.18",
        result["ledger"]["funding_settlements"] == 3
        and result["ledger"]["funding_total"] == "-0.18",
        {
            "settlements": result["ledger"]["funding_settlements"],
            "total": result["ledger"]["funding_total"],
        },
    )
    chk.check(
        "5d 冻结跨结算仍生效", result["freeze"]["required"] is True, result["freeze"]
    )
    bridge = result["bridge"]["assets"]["USDT"]
    chk.check(
        "5d 差额可由桥接解释", bridge["balanced"] and bridge["delta"] == "0", bridge
    )
    chk.check(
        "5d 冲突仍未核清",
        _ledger_state(db)["open_conflicts"] == 1,
        _ledger_state(db)["open_conflicts"],
    )
    return batches


def _exercise_13(reconciler, db, chk):
    batches = []
    open_events = [
        _fill_event(
            "fill-open-13",
            "buy",
            "1.26",
            _ENTRY_PX,
            fee="0.299565",
            realized="0",
            decision_id="dec-open-13",
            occurred_at_ms=_OPEN_MS,
        ),
    ]

    # 13a 人工改保护价：远端触发价被改到 46000，归属记为 manual
    local, remote = _pair()
    local["watermark"] = _watermark("c-1301")
    remote["watermark"] = _watermark("c-1301")
    remote["algos"] = [
        _algo(sl_trigger_px="46000", owner="manual", updated_by="operator")
    ]
    result = reconciler.reconcile(
        local,
        remote,
        list(open_events),
        batch_id="scn13-manual-trigger",
        now_ms=_NOW_MS,
    )
    batches.append(result)
    diff = _expected(
        result, chk, "protection_trigger_mismatch", status=_STATUS_MISMATCH
    )
    chk.check(
        "13a 归属记为人工", diff["detail"]["attribution"] == "manual", diff["detail"]
    )
    chk.check(
        "13a 触发价原值可追溯",
        diff["local"] == _STOP_PX and diff["remote"] == "46000",
        diff,
    )
    attribution_rows = db.execute(
        "SELECT owner, basis FROM v42_attribution WHERE batch_id=?",
        ("scn13-manual-trigger",),
    ).fetchall()
    chk.check(
        "13a 归属记录已落库",
        bool(attribution_rows) and attribution_rows[0][0] == "manual",
        attribution_rows,
    )

    # 13b 手动平仓：本地仍有仓，交易所已平，并留下手工平仓单
    local, remote = _pair()
    local["watermark"] = _watermark("c-1302")
    remote["watermark"] = _watermark("c-1302")
    remote["positions"] = []
    remote["orders"] = {
        "active": [],
        "manual": [
            {
                "cl_ord_id": "c-manual-close-13",
                "ord_id": "ord-manual-close-13",
                "inst_id": _INST,
                "side": "sell",
                "pos_side": "long",
                "sz": "1.26",
                "px": "47400",
                "state": "filled",
                "reduce_only": True,
                "source": "manual",
            }
        ],
    }
    result = reconciler.reconcile(
        local,
        remote,
        list(open_events),
        batch_id="scn13-manual-close",
        now_ms=_NOW_MS + 1_000,
    )
    batches.append(result)
    missing = _expected(result, chk, "position_missing_remote", status=_STATUS_MISMATCH)
    chk.check(
        "13b 缺失仓位归属人工平仓",
        missing["detail"]["attribution"] == "manual"
        and missing["detail"]["attribution_basis"] == "manual_close_order",
        missing["detail"],
    )
    external = _expected(result, chk, "external_order_detected")
    chk.check(
        "13b 手工平仓单原值保留",
        external["remote"]["cl_ord_id"] == "c-manual-close-13",
        external,
    )
    chk.check(
        "13b 账本仍为 1.26 张，账实差异可见",
        result["ledger"]["derived_positions"].get(_INST) == "1.26"
        and _find(result, "ledger_position_mismatch") is not None,
        {
            "positions": result["ledger"]["derived_positions"],
            "codes": result["difference_codes"],
        },
    )

    # 13c 外部挂单：来源未知，进入恢复，不得加单
    local, remote = _pair()
    local["watermark"] = _watermark("c-1303")
    remote["watermark"] = _watermark("c-1303")
    remote["orders"]["active"] = [
        {
            "cl_ord_id": "c-ext-open-13",
            "ord_id": "ord-ext-open-13",
            "inst_id": _INST,
            "side": "buy",
            "pos_side": "long",
            "sz": "0.5",
            "px": "47100",
            "state": "live",
            "reduce_only": False,
            "source": "external",
        }
    ]
    result = reconciler.reconcile(
        local,
        remote,
        list(open_events),
        batch_id="scn13-external-order",
        now_ms=_NOW_MS + 2_000,
    )
    batches.append(result)
    diff = _expected(result, chk, "unknown_order_discovered", status=_STATUS_MISMATCH)
    chk.check(
        "13c 未知来源归属外部",
        diff["detail"]["attribution"] == "external",
        diff["detail"],
    )
    chk.check(
        "13c 外部挂单号可追溯", diff["remote"]["cl_ord_id"] == "c-ext-open-13", diff
    )
    chk.check(
        "13c 未知来源进入恢复（冻结请求非空）",
        result["freeze"]["required"] is True and bool(result["freeze"]["reasons"]),
        result["freeze"],
    )
    chk.check("13c 未产生任何新增动作", result["actions"] == [], result["actions"])
    return batches
