"""因子代码的静态检查与受限执行。

注意：这是"纵深防御"的第一层，不是真正的安全沙箱。
生产环境请把因子执行放进容器 / 子进程 / 无网络环境。
"""
import ast
import builtins
import contextlib
import math
import signal

import numpy as np
import pandas as pd

ALLOWED_IMPORTS = {"numpy", "pandas", "math"}
FORBIDDEN_NAMES = {
    "eval", "exec", "compile", "open", "input", "__import__", "globals", "locals",
    "vars", "getattr", "setattr", "delattr", "breakpoint", "exit", "quit",
}
FORBIDDEN_ATTRS = {
    "read_csv", "read_parquet", "read_pickle", "read_json", "read_excel", "read_sql",
    "to_csv", "to_parquet", "to_pickle", "to_json", "to_excel", "to_sql", "to_hdf",
    "eval", "query", "system", "popen",
}
_SAFE_NAMES = [
    "abs", "all", "any", "min", "max", "sum", "len", "range", "enumerate", "zip",
    "float", "int", "bool", "str", "list", "dict", "tuple", "set", "round", "sorted",
    "isinstance", "map", "filter", "reversed", "pow", "divmod", "slice",
    "Exception", "ValueError", "TypeError", "KeyError", "ZeroDivisionError", "ArithmeticError",
]


class CodeRejected(Exception):
    pass


def validate_code(code: str) -> None:
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise CodeRejected(f"语法错误: {e}")
    has_compute = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] not in ALLOWED_IMPORTS:
                    raise CodeRejected(f"禁止导入模块: {a.name}")
        elif isinstance(node, ast.ImportFrom):
            if (node.module or "").split(".")[0] not in ALLOWED_IMPORTS:
                raise CodeRejected(f"禁止导入模块: {node.module}")
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            raise CodeRejected(f"禁止使用: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") or node.attr in FORBIDDEN_ATTRS:
                raise CodeRejected(f"禁止访问属性: {node.attr}")
        elif isinstance(node, ast.FunctionDef) and node.name == "compute":
            has_compute = True
    if not has_compute:
        raise CodeRejected("缺少 compute(data, window) 函数")


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name.split(".")[0] not in ALLOWED_IMPORTS:
        raise ImportError(f"禁止导入: {name}")
    return builtins.__import__(name, globals, locals, fromlist, level)


def load_compute(code: str):
    validate_code(code)
    safe_builtins = {n: getattr(builtins, n) for n in _SAFE_NAMES}
    safe_builtins["__import__"] = _safe_import
    ns = {"__builtins__": safe_builtins, "np": np, "pd": pd, "math": math, "__name__": "factor_module"}
    exec(compile(code, "<factor>", "exec"), ns)
    fn = ns.get("compute")
    if not callable(fn):
        raise CodeRejected("compute 不可调用")
    return fn


@contextlib.contextmanager
def time_limit(seconds: int):
    if not hasattr(signal, "SIGALRM"):  # Windows 无此信号，跳过超时保护
        yield
        return

    def handler(signum, frame):
        raise TimeoutError(f"因子计算超过 {seconds}s")

    old = signal.signal(signal.SIGALRM, handler)
    signal.alarm(int(seconds))
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
