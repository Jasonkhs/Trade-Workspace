"""V4.2 运行管理策略（S1）。

本模块只放纯函数和内存对象：五态与阈值、错误分级、脱敏、时钟换算、
退避计算、连接预算和告警去重键。所有网络访问、账户访问和文件系统访问
均不在此处发生。
"""

from __future__ import annotations

import hashlib
import json
import re
import socket

# 规则版本随每次状态转换一起落库；草案未定稿前保持草案标识。
RULE_VERSION = "v4.2-draft-0.1"

NORMAL = "NORMAL"
CAUTION = "CAUTION"
DELEVERAGING = "DELEVERAGING"
HALT = "HALT"
RECOVERY = "RECOVERY"
FIVE_STATES = (NORMAL, CAUTION, DELEVERAGING, HALT, RECOVERY)

# 重试分级：依赖故障可退避重试，其余一律先停发并留人工。
RETRY_DEPENDENCY = "dependency"
RETRY_AUTH = "auth"
RETRY_CONTRACT = "contract"
RETRY_LOGIC = "logic"
RETRY_UNKNOWN = "unknown"

SUPPORTED_RECONCILE_STATUS = ("matched", "mismatch", "pending")


def thresholds(test_mode: bool) -> dict:
    """演练阈值。

    草案第 10 节尚未批准真实阈值；这里给出仅用于离线演练的保守值，
    生产模式采用更严的时钟阈值，且默认风险参数未批准、禁止开仓。
    """
    return {
        "clock_offset_limit_s": 2.0 if test_mode else 1.0,
        "clock_drift_limit_s": 1.0 if test_mode else 0.5,
        "hibernation_gap_s": 120.0,
        "heartbeat_timeout_s": 30.0 if test_mode else 90.0,
        "max_pool": 4 if test_mode else 8,
        "logic_freeze_after": 3,
        "retry_base_s": 0.5,
        "retry_cap_s": 30.0,
        "response_tolerance_s": 1.0,
        "old_latency_window_s": 10.0,
    }


def alert_dedup_key(accident: str, stage: str, channel: str) -> str:
    """同一事故、阶段与通道只保留一条告警。"""
    raw = f"{accident}|{stage}|{channel}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def error_code(error: BaseException) -> str | None:
    """提取可用于分类的错误码，去掉可能带账户信息的原文。"""
    for attr in ("winerror", "errno", "code", "status"):
        value = getattr(error, attr, None)
        if value is not None:
            return str(value)
    return None


def classify_failure(stage: str, error: BaseException) -> dict:
    """按阶段与异常类型分级，并返回已脱敏的异常链。"""
    error_type = type(error).__name__
    text = f"{error_type}: {error}".lower()

    if isinstance(error, PermissionError) or any(
        token in text
        for token in ("unauthorized", "invalid api key", "signature", "forbidden")
    ):
        retry_class = RETRY_AUTH
    elif isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)):
        retry_class = RETRY_CONTRACT
    elif isinstance(error, (KeyError, IndexError, ValueError, TypeError)):
        retry_class = RETRY_CONTRACT
    elif isinstance(
        error, (ConnectionError, TimeoutError, socket.timeout, socket.gaierror)
    ):
        retry_class = RETRY_DEPENDENCY
    elif isinstance(error, OSError):
        # 端口不足、连接重置、连接超时都按依赖故障退避，不叠加逻辑错误。
        retry_class = RETRY_DEPENDENCY
    elif isinstance(
        error, (AssertionError, RuntimeError, ArithmeticError, LookupError)
    ):
        retry_class = RETRY_LOGIC
    else:
        retry_class = RETRY_UNKNOWN

    return {
        "stage": stage,
        "retry_class": retry_class,
        "retryable": retry_class == RETRY_DEPENDENCY,
        "error_type": error_type,
        "error_code": error_code(error),
        "chain": error_chain(error),
    }


def error_chain(error: BaseException, limit: int = 6) -> list[dict]:
    """沿 cause/context 生成脱敏异常链。"""
    chain: list[dict] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and len(chain) < limit:
        if id(current) in seen:
            break
        seen.add(id(current))
        chain.append(
            {
                "type": type(current).__name__,
                "message": sanitize(str(current)),
                "error_code": error_code(current),
            }
        )
        nxt = current.__cause__
        if nxt is None and not current.__suppress_context__:
            nxt = current.__context__
        current = nxt
    return chain


# --- 脱敏 ---------------------------------------------------------------

_SECRET_PAIR_RE = re.compile(
    r"(?i)(?P<key>api[-_ ]?key|apikey|x-api-key|secret[-_ ]?key|secretkey|secret|"
    r"passphrase|password|passwd|token|access[-_ ]?token|authorization|cookie|"
    r"private[-_ ]?key|ok-access-[a-z-]+)"
    r"(?P<sep>[\"']?\s*[:=]\s*[\"']?)"
    r"(?P<value>[^\"'\s,;}\]]+)"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]+")
_SK_RE = re.compile(r"(?i)\bsk-[A-Za-z0-9_\-]{6,}")
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{12,}\b")
_HEX_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])")
_LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{24,}(?![A-Za-z0-9_\-])")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
    re.S,
)
_SECRET_KEY_NAME_RE = re.compile(
    r"(?i)(api[-_ ]?key|apikey|x-api-key|secret|passphrase|password|passwd|"
    r"token|authorization|cookie|private[-_ ]?key|ok-access-)"
)


def _mask_long_token(match: re.Match[str]) -> str:
    token = match.group(0)
    has_upper = any(ch.isupper() for ch in token)
    has_lower = any(ch.islower() for ch in token)
    has_digit = any(ch.isdigit() for ch in token)
    return "***" if has_upper and has_lower and has_digit else token


def _mask_pair(match: re.Match[str]) -> str:
    return f"{match.group('key')}{match.group('sep')}***"


def sanitize(value: object, limit: int = 2000) -> str:
    """把任意文本中的凭据、令牌和请求头值替换为 ***。"""
    text = value if isinstance(value, str) else str(value)
    text = _PRIVATE_KEY_RE.sub("***", text)
    text = _BEARER_RE.sub("Bearer ***", text)
    text = _SK_RE.sub("sk-***", text)
    text = _AWS_KEY_RE.sub("***", text)
    text = _HEX_RE.sub("***", text)
    text = _LONG_TOKEN_RE.sub(_mask_long_token, text)
    text = _SECRET_PAIR_RE.sub(_mask_pair, text)
    if len(text) > limit:
        text = text[:limit] + "...[截断]"
    return text


def sanitize_value(value: object, depth: int = 0) -> object:
    """递归脱敏字典、列表与字符串，保留可 JSON 序列化的结构。"""
    if depth > 8:
        return "***"
    if isinstance(value, str):
        return sanitize(value)
    if isinstance(value, (bytes, bytearray)):
        return "***"
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in value.items():
            name = str(key)
            # 键名本身表明是凭据时，值整体替换，避免脱离键名后无法识别。
            if _SECRET_KEY_NAME_RE.search(name) and not isinstance(
                item, (dict, list, tuple)
            ):
                result[name] = "***"
            else:
                result[name] = sanitize_value(item, depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, depth + 1) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return sanitize(repr(value))


# --- 时钟 ---------------------------------------------------------------


def clock_offset(
    exchange_time_s: float, local_wall_s: float, rtt_s: float
) -> tuple[float, float]:
    """用请求往返中点估计交易所与本地的时差，半个往返作为不确定度。"""
    midpoint = local_wall_s - max(0.0, rtt_s) / 2.0
    return exchange_time_s - midpoint, max(0.0, rtt_s) / 2.0


def response_is_future(
    exchange_time_s: float,
    received_wall_s: float,
    rtt_s: float,
    tolerance_s: float,
) -> bool:
    """只有在超出往返不确定度和容差时才判为未来时间。"""
    return exchange_time_s > received_wall_s + max(0.0, rtt_s) / 2.0 + tolerance_s


def backoff_delay(
    attempt: int,
    *,
    base_s: float = 0.5,
    cap_s: float = 30.0,
    seed: str = "",
) -> float:
    """指数退避加确定性扰动；同一输入可复现，便于离线留证。"""
    exponent = min(max(0, attempt - 1), 10)
    raw = min(cap_s, base_s * (2**exponent))
    digest = hashlib.sha256(f"{seed}|{attempt}".encode("utf-8")).hexdigest()
    jitter = (int(digest[:4], 16) / 65535.0 - 0.5) * 0.2
    return round(max(0.05, min(cap_s, raw * (1.0 + jitter))), 3)


# --- 连接预算 -----------------------------------------------------------


class ConnectionBudget:
    """按主机复用连接的固定上限池，只做计量，不建立真实连接。"""

    def __init__(self, max_pool: int) -> None:
        self.max_pool = max(1, int(max_pool))
        self.pool_size = 0
        self.created_total = 0
        self.reused_total = 0
        self.failed_acquire = 0
        self.in_use = 0
        self.peak = 0
        self._hosts: dict[str, dict[str, int]] = {}

    def _host(self, host: str) -> dict[str, int]:
        return self._hosts.setdefault(
            host, {"idle": 0, "created": 0, "reused": 0, "failed": 0}
        )

    def acquire(self, host: str, *, fail: bool = False) -> dict:
        stats = self._host(host)
        if fail:
            self.failed_acquire += 1
            stats["failed"] += 1
            return {"event": "port_unavailable", "ok": False}
        if stats["idle"] > 0:
            stats["idle"] -= 1
            stats["reused"] += 1
            self.reused_total += 1
            event = "reused"
        elif self.pool_size < self.max_pool:
            self.pool_size += 1
            stats["created"] += 1
            self.created_total += 1
            event = "created"
        else:
            # 已达固定上限：等待复用，不再新建连接。
            stats["reused"] += 1
            self.reused_total += 1
            event = "reused_at_cap"
        self.in_use += 1
        self.peak = max(self.peak, self.in_use)
        return {"event": event, "ok": True}

    def release(self, host: str) -> None:
        stats = self._host(host)
        if self.in_use > 0:
            self.in_use -= 1
            stats["idle"] = min(stats["idle"] + 1, self.pool_size)
        else:
            stats["idle"] = min(stats["idle"] + 1, self.pool_size)

    def snapshot(self) -> dict:
        return {
            "max_pool": self.max_pool,
            "pool_size": self.pool_size,
            "created_total": self.created_total,
            "reused_total": self.reused_total,
            "failed_acquire": self.failed_acquire,
            "in_use": self.in_use,
            "peak": self.peak,
            "hosts": {host: dict(stats) for host, stats in self._hosts.items()},
        }
