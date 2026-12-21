"""表 6、7 的受限公式语言。只解释白名单函数树，不执行模型生成的代码。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd

FIELD_NAMES = ("open", "high", "low", "close", "volume", "amount", "change", "vwap")
# x、y、cond 是可嵌套的表达式。N（窗口）、n（幂指数）、q（分位数）只能是字面量。
_ARGUMENTS = {
    **dict.fromkeys(("Add", "Sub", "Mul", "Div"), "x,y"),
    **dict.fromkeys(("Log", "Abs", "Sign"), "x"),
    "Power": "x,n",
    **dict.fromkeys(
        (
            "Mean",
            "Std",
            "Var",
            "Sum",
            "Max",
            "Min",
            "Med",
            "Mad",
            "Rank",
            "Count",
            "Ref",
            "Delta",
            "IdxMax",
            "IdxMin",
            "Resi",
            "Slope",
            "Rsquare",
            "Skew",
            "Kurt",
        ),
        "x,N",
    ),
    "Quantile": "x,N,q",
    "Corr": "x,y,N",
    "Cov": "x,y,N",
    "If": "cond,x,y",
    **dict.fromkeys(("Gt", "Lt", "Ge", "Le", "Eq", "Ne", "And", "Or"), "x,y"),
    "Not": "x",
}
OPERATOR_SIGNATURES = tuple(f"{name}({args})" for name, args in _ARGUMENTS.items())
_MAX_LENGTH = 1024
_MAX_NODES = 96
_MAX_DEPTH = 12
_MAX_FIELDS = 3
_MAX_WINDOW = 504
_MAX_POWER = 8
_MAX_LITERAL = 1e12
_TOKEN = re.compile(
    r"\s+|\$?[A-Za-z_][A-Za-z_0-9]*|[(),]|"
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
)


@dataclass(frozen=True)
class _Call:
    name: str
    arguments: tuple[_Node, ...]


type _Node = _Call | str | float


def _validate_literal(role: str, value: float) -> None:
    if role == "N" and not (value.is_integer() and 1 <= value <= _MAX_WINDOW):
        raise ValueError(
            f"窗口或滞后 N 必须是 1 至 {_MAX_WINDOW} 的正整数，不得引用未来"
        )
    if role == "n" and abs(value) > _MAX_POWER:
        raise ValueError(f"Power 的指数绝对值不得超过 {_MAX_POWER}")
    if role == "q" and not 0 <= value <= 1:
        raise ValueError("Quantile 分位数 q 必须在 [0,1] 内")


class _Parser:
    """按各函数的固定参数表解析，表达式以外的任何字符都必须被拒绝。"""

    def __init__(self, expression: str) -> None:
        if not isinstance(expression, str) or not 1 <= len(expression) <= _MAX_LENGTH:
            raise ValueError(f"公式必须为 1 至 {_MAX_LENGTH} 字符的字符串")
        self.tokens = []
        position = 0
        while position < len(expression):
            match = _TOKEN.match(expression, position)
            if not match:
                raise ValueError(f"公式在位置 {position + 1} 有非法字符")
            token = match.group()
            if not token.isspace():
                self.tokens.append(token)
            position = match.end()
        self.position = 0
        self.nodes = 0
        self.fields: set[str] = set()

    def _next(self, expected: str | None = None) -> str:
        if self.position >= len(self.tokens):
            raise ValueError("公式不完整")
        token = self.tokens[self.position]
        if expected is not None and token != expected:
            raise ValueError(f"公式参数数量或标点错误，预期 {expected}")
        self.position += 1
        return token

    def _node(self, depth: int) -> _Node:
        self.nodes += 1
        if self.nodes > _MAX_NODES:
            raise ValueError(f"公式超过 {_MAX_NODES} 个节点")
        token = self._next()
        if token.startswith("$"):
            field = token[1:]
            if field not in FIELD_NAMES:
                raise ValueError(f"非法行情字段 {token}")
            self.fields.add(field)
            if len(self.fields) > _MAX_FIELDS:
                raise ValueError(f"公式最多使用 {_MAX_FIELDS} 种不同字段")
            return field

        if token in _ARGUMENTS:
            if depth >= _MAX_DEPTH:
                raise ValueError(f"公式嵌套不得超过 {_MAX_DEPTH} 层")
            self._next("(")
            arguments = []
            for index, role in enumerate(_ARGUMENTS[token].split(",")):
                if index:
                    self._next(",")
                argument = self._node(depth + 1)
                if role in ("N", "n", "q") and not isinstance(argument, float):
                    raise ValueError(f"参数 {role} 必须是数值字面量")
                if isinstance(argument, float):
                    _validate_literal(role, argument)
                arguments.append(argument)
            self._next(")")
            return _Call(token, tuple(arguments))

        try:
            value = float(token)
        except ValueError as error:
            raise ValueError(f"未知算子或非法参数 {token}") from error
        if not np.isfinite(value) or abs(value) > _MAX_LITERAL:
            raise ValueError(f"字面量必须有限且绝对值不超过 {_MAX_LITERAL:g}")
        return value

    def parse(self) -> _Node:
        tree = self._node(depth=0)
        if self.position != len(self.tokens):
            raise ValueError("只允许一个完整公式")
        if not self.fields:
            raise ValueError("公式至少需要一个行情字段")
        return tree


def _format(node: _Node) -> str:
    if isinstance(node, _Call):
        return f"{node.name}({','.join(_format(item) for item in node.arguments)})"
    if isinstance(node, str):
        return "$" + node
    return str(int(node)) if node.is_integer() else repr(node)


def canonical(expression: str) -> str:
    """验证并规范化空白与数值写法，不改变非交换算子的参数顺序。"""
    return _format(_Parser(expression).parse())


_ARITHMETIC = {
    "Add": np.add,
    "Sub": np.subtract,
    "Mul": np.multiply,
    "Div": np.divide,
    "Log": np.log,
    "Abs": np.abs,
    "Sign": np.sign,
}
_LOGICAL = {
    "Gt": np.greater,
    "Lt": np.less,
    "Ge": np.greater_equal,
    "Le": np.less_equal,
    "Eq": np.equal,
    "Ne": np.not_equal,
    "And": np.logical_and,
    "Or": np.logical_or,
    "Not": np.logical_not,
}
# 每批约一百万个浮点值。避免同时为所有日期、股票和窗口复制三维数据。
_WINDOW_BATCH_SIZE = 1_000_000


def _center(values: np.ndarray) -> np.ndarray:
    """先减窗口首项，常量序列能保持严格的零方差。"""
    differences = values - values[..., :1]
    return differences - differences.mean(axis=-1, keepdims=True)


def _inner(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    return np.sum(left * right, axis=-1)


def _window_statistic(
    name: str, values: np.ndarray, other: np.ndarray | None
) -> np.ndarray:
    """values 以最老日至最新日为末轴。滚动回归均包含截距项。"""
    size = values.shape[-1]
    # 直接求当前窗，避免增量加减使早已离窗的大数污染小尺度的均值和方差。
    if name == "Sum":
        return values.sum(axis=-1)
    if name == "Mean":
        return values.mean(axis=-1)
    if name in ("IdxMax", "IdxMin"):
        locate = np.argmax if name == "IdxMax" else np.argmin
        # 沿用从 1 开始的窗内位置，遇到并列取最早的一次。
        return np.where(
            np.isfinite(values).all(axis=-1), locate(values, axis=-1) + 1, np.nan
        )

    centered = _center(values)
    if name in ("Var", "Std"):
        variance = _inner(centered, centered) / (size - 1)
        return np.sqrt(variance) if name == "Std" else variance
    if name == "Mad":
        return np.mean(np.abs(centered), axis=-1)
    if name in ("Skew", "Kurt"):
        # 样本校正后的偏度与超额峰度，常数序列无定义。
        deviation = np.sqrt(np.mean(centered**2, axis=-1, keepdims=True))
        standard = centered / deviation
        if name == "Skew":
            return (
                np.sqrt(size * (size - 1)) / (size - 2) * np.mean(standard**3, axis=-1)
            )
        excess = np.mean(standard**4, axis=-1) - 3
        return (size - 1) * ((size + 1) * excess + 6) / ((size - 2) * (size - 3))

    if other is not None:
        centered_other = _center(other)
        product = _inner(centered, centered_other)
        if name == "Cov":
            return product / (size - 1)
        denominator = np.sqrt(_inner(centered, centered)) * np.sqrt(
            _inner(centered_other, centered_other)
        )
        return np.clip(product / denominator, -1.0, 1.0)

    time = np.arange(size, dtype=float) - (size - 1) / 2
    time_square = np.dot(time, time)
    slope = _inner(centered, time) / time_square
    if name == "Slope":
        return slope
    if name == "Resi":
        return centered[..., -1] - slope * time[-1]
    # 带截距的一元线性回归 R² = 回归平方和 / 总平方和。
    return np.clip(slope**2 * time_square / _inner(centered, centered), 0.0, 1.0)


def _batched_rolling(
    name: str, values: np.ndarray, size: int, other: np.ndarray | None
) -> np.ndarray:
    result = np.full(values.shape, np.nan)
    minimum = {
        "Mean": 1,
        "Sum": 1,
        "IdxMax": 1,
        "IdxMin": 1,
        "Mad": 1,
        "Skew": 3,
        "Kurt": 4,
    }.get(name, 2)
    if size < minimum or len(values) < size:
        return result

    views = np.lib.stride_tricks.sliding_window_view(values, size, axis=0)
    other_views = (
        np.lib.stride_tricks.sliding_window_view(other, size, axis=0)
        if other is not None
        else None
    )
    batch = max(1, _WINDOW_BATCH_SIZE // (values.shape[1] * size))
    for start in range(0, len(views), batch):
        end = min(len(views), start + batch)
        other_batch = other_views[start:end] if other_views is not None else None
        result[start + size - 1 : end + size - 1] = _window_statistic(
            name, views[start:end], other_batch
        )
    return result


def _rolling(
    name: str,
    values: np.ndarray,
    size: int,
    *,
    quantile: float | None = None,
    other: np.ndarray | None = None,
) -> np.ndarray:
    if name in ("Ref", "Delta"):
        result = np.full(values.shape, np.nan)
        result[size:] = values[:-size]
        return result if name == "Ref" else values - result
    if name in (
        "Mean",
        "Sum",
        "Var",
        "Std",
        "Mad",
        "IdxMax",
        "IdxMin",
        "Slope",
        "Resi",
        "Rsquare",
        "Skew",
        "Kurt",
        "Corr",
        "Cov",
    ):
        return _batched_rolling(name, values, size, other)
    if name == "Count":
        # 有 N 个日期后才报告计数，窗口内缺测的日期不算有效观测。
        counted = pd.DataFrame(values).rolling(size, min_periods=0).count()
        counted.iloc[: size - 1] = np.nan
        return counted.to_numpy()

    window = pd.DataFrame(values).rolling(size, min_periods=size)
    if name == "Rank":
        return window.rank(method="average", pct=True).to_numpy()
    if name == "Quantile":
        return window.quantile(quantile).to_numpy()
    function = {
        "Max": window.max,
        "Min": window.min,
        "Med": window.median,
    }[name]
    return function().to_numpy()


def _calculate(name: str, arguments: list) -> np.ndarray:
    if name in _ARITHMETIC:
        return _ARITHMETIC[name](*arguments)
    if name == "Power":
        base, exponent = arguments
        return np.where(np.isfinite(base), np.power(base, exponent), np.nan)
    if name == "If":
        condition, yes, no = arguments
        return np.where(np.isfinite(condition), np.where(condition, yes, no), np.nan)
    if name in _LOGICAL:
        # NaN 与任何数的比较均不可作为真或假的交易信号。
        valid = np.isfinite(arguments[0])
        if len(arguments) == 2:
            valid &= np.isfinite(arguments[1])
        return np.where(valid, _LOGICAL[name](*arguments), np.nan)
    if name in ("Corr", "Cov"):
        return _rolling(name, arguments[0], int(arguments[2]), other=arguments[1])
    if name == "Quantile":
        return _rolling(name, arguments[0], int(arguments[1]), quantile=arguments[2])
    return _rolling(name, arguments[0], int(arguments[1]))


def evaluate(expression: str, fields: Mapping[str, pd.DataFrame]) -> pd.DataFrame:
    """仅访问表达式引用的列；每个节点都将无定义的结果转为 NaN。"""
    parser = _Parser(expression)
    tree = parser.parse()
    missing = sorted(parser.fields.difference(fields))
    if missing:
        raise ValueError(f"当前行情缺少字段 {', '.join(missing)}")
    template = fields[min(parser.fields)]
    if not isinstance(template, pd.DataFrame) or template.empty:
        raise ValueError("行情字段必须为非空日期×股票表")
    if (
        not template.index.is_monotonic_increasing
        or not template.index.is_unique
        or not template.columns.is_unique
    ):
        raise ValueError("行情必须按日期严格升序，股票代码不能重复")

    arrays = {}
    for name in parser.fields:
        field = fields[name]
        if not isinstance(field, pd.DataFrame) or not (
            template.index.equals(field.index)
            and template.columns.equals(field.columns)
        ):
            raise ValueError(f"{name} 与其他字段的日期或股票未对齐")
        try:
            values = field.to_numpy(dtype=float, na_value=np.nan)
        except (TypeError, ValueError) as error:
            raise ValueError(f"{name} 不是数值表") from error
        arrays[name] = (
            np.where(np.isfinite(values), values, np.nan)
            if np.isinf(values).any()
            else values
        )

    def compute(node: _Node) -> np.ndarray:
        if isinstance(node, str):
            return arrays[node]
        if isinstance(node, float):
            return np.broadcast_to(node, template.shape)
        arguments = [
            argument if role in ("N", "n", "q") else compute(argument)
            for role, argument in zip(
                _ARGUMENTS[node.name].split(","), node.arguments, strict=True
            )
        ]
        result = _calculate(node.name, arguments)
        if np.isinf(result).any():
            result = np.where(np.isfinite(result), result, np.nan)
        return result

    with np.errstate(divide="ignore", invalid="ignore", over="ignore", under="ignore"):
        output = compute(tree)
    return pd.DataFrame(output, index=template.index, columns=template.columns)
