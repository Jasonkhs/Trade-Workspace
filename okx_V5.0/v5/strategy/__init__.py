"""M03 观点与研究入口。"""

from .forecast import block_estimate, estimate, rolling_splits, training_manifest
from .registry import ResearchRegistry
from .scenario import scenario_events, scenario_round
from .signals import ema_direction, ema_signal, generate_signals, history_view

__all__ = [
    "block_estimate",
    "estimate",
    "rolling_splits",
    "training_manifest",
    "ResearchRegistry",
    "scenario_events",
    "scenario_round",
    "generate_signals",
    "ema_direction",
    "ema_signal",
    "history_view",
]
