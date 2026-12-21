"""v5.0 交易核心。只接入隔离的模拟账户，订单出口由显式提供的本地模拟器实现。"""

from __future__ import annotations

import json
from pathlib import Path

from .common import PERP, SPOT, Rejection, Wire, header, label, require, time
from .continuation import verify_checkpoint
from .execution import OrderManager
from .ledger import Ledger, select_funding
from .legacy import (
    diagnose_account,
    diagnose_legacy_approvals,
    map_mode,
    map_risk,
    reserve_legacy_intent,
)
from .planner import Planner
from .policy import (
    evaluate_state,
    expected_shortfall,
    synthetic_context,
    synthetic_limits,
)
from .reconciliation import Reconciler
from .research import compare_candidates, robust_kelly
from .risk import RiskController
from .storage import Store

__all__ = [
    "diagnose_account",
    "diagnose_legacy_approvals",
    "map_mode",
    "map_risk",
    "TradingEngine",
    "PERP",
    "SPOT",
    "Rejection",
    "header",
    "evaluate_state",
    "expected_shortfall",
    "synthetic_context",
    "synthetic_limits",
    "select_funding",
    "compare_candidates",
    "robust_kelly",
]


class TradingEngine:
    """单账户组合入口。组件间通过同一已提交事实库交接，复核不依赖调用方缓存。"""

    def __init__(
        self,
        path: str | Path,
        *,
        account_id: str,
        run_id: str,
        environment: str = "offline",
        mode: str = "replay",
    ):
        store = Store(
            path,
            account_id=account_id,
            run_id=run_id,
            environment=environment,
            mode=mode,
        )
        self._store = store
        self.ledger = Ledger(store)
        self.reconciler = Reconciler(self.ledger)
        self.planner = Planner(self.ledger)
        self.risk = RiskController(self.ledger)
        self.orders = OrderManager(self.risk)
        self.initialize = self.ledger.initialize
        self.apply_event = self.ledger.apply_event
        self.apply_protection = self.ledger.apply_protection
        self.settle = self.ledger.settle
        self.reconcile = self.reconciler.reconcile
        self.plan = self.planner.plan
        self.plan_round = self.planner.plan_round
        self.review_batch = self.risk.review_batch
        self.submit = self.orders.submit
        self.cancel = self.orders.cancel
        self.query = self.orders.query
        self.on_report = self.orders.reports.on_report
        self.state = self.ledger.state
        self.audit = store.audit

    def freeze(self, reason: str, at: str, reference: str) -> str:
        """独立人工停止入口。回放模式只保留锁，不接收解除命令。"""
        time(at)
        with self._store.transaction():
            return self._store.freeze(label(reason, "reason"), at, reference)

    def resume_checkpoint(self) -> Wire:
        """纯本地历史回放续播的二次查验。下次同刻独立对账前没有新时段的权限。"""
        return verify_checkpoint(self.ledger)

    def decision(self, decision_id: str) -> Wire:
        """读取决策原件、实际输入与审批链。返回独立副本，不能据此修改原件。"""
        with self._store.transaction(write=False):
            row = self._store.db.execute(
                "SELECT * FROM decisions WHERE decision_id=?", (decision_id,)
            ).fetchone()
            require(row, "decision.unknown")
            approvals = list(
                self._store.db.execute(
                    "SELECT body FROM approvals WHERE decision_id=? ORDER BY rowid",
                    (decision_id,),
                )
            )
            return {
                "inputs": json.loads(row["inputs"]),
                "fingerprint": row["fingerprint"],
                "snapshot": json.loads(row["snapshot"]),
                "plan": json.loads(row["result"]) if row["result"] else None,
                "approvals": [json.loads(item["body"]) for item in approvals],
            }

    def reserve_legacy_intent(
        self, old: Wire, *, time_in_force: str, max_slippage_bps: str
    ) -> Wire:
        return reserve_legacy_intent(
            self._store,
            old,
            time_in_force=time_in_force,
            max_slippage_bps=max_slippage_bps,
        )

    def close(self):
        self._store.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
