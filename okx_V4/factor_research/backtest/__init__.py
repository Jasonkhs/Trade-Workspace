"""回测层公共接口（契约见 ``.agentdocs/architecture.md``）。

``run_backtest`` 返回 ledger / positions / trades / metrics / attribution / diagnostics；
``run_capacity_analysis`` / ``run_sensitivity`` / ``run_stress_scenarios`` 提供容量、敏感性与
类比冲击情景。实现按职责拆在 helpers（面板/成交）、engine（主循环）、metrics（指标与归因）、
scenarios（情景）四个模块，本文件只做导出。
"""

from __future__ import annotations

from .engine import run_backtest
from .helpers import DEFAULTS, SUPPORTED_METHODS, default_config
from .scenarios import run_capacity_analysis, run_sensitivity, run_stress_scenarios

__all__ = [
    "DEFAULTS",
    "SUPPORTED_METHODS",
    "default_config",
    "run_backtest",
    "run_capacity_analysis",
    "run_sensitivity",
    "run_stress_scenarios",
]
