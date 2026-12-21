"""Safe paper-trading orchestration layer (phase 1).

This package wires the existing strategy, risk, execution and persistence
modules into one deterministic, network-free harness. It never imports the
live OKX client, never reads credentials, and refuses live order routing. The
only execution backend is a paper broker that cannot reach the network.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
# All application packages now live directly in the project root.
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

__version__ = "0.1.0"

__all__ = ["__version__"]
