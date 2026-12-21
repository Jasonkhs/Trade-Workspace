"""Startup recovery: exchange is authoritative; compare local DB and block on uncertainty."""
import json
import math


def _position_map(rows):
    result = {}
    for row in rows or []:
        inst = row.get("instId")
        pos = float(row.get("pos") or 0)
        side = row.get("posSide", "net")
        key = f"{inst}:{side}"
        if inst:
            result[key] = pos
    return result


def _orders_map(rows):
    result = {}
    terminal = {"filled", "canceled", "cancelled", "rejected", "mmp_canceled"}
    for row in rows or []:
        if str(row.get("state", "")).lower() in terminal:
            continue
        cid = row.get("clOrdId") or row.get("ordId") or row.get("algoId")
        if cid:
            result[cid] = {
                "instId": row.get("instId"),
                "state": row.get("state"),
                "sz": row.get("sz"),
                "accFillSz": row.get("accFillSz"),
                "side": row.get("side"),
                "posSide": row.get("posSide", "net"),
                "slTriggerPx": row.get("slTriggerPx"),
                "slOrdPx": row.get("slOrdPx"),
            }
    return result


class StateRecovery:
    def __init__(self, client, store, notifier=None, tolerance=1e-10):
        self.client, self.store, self.notifier = client, store, notifier
        self.tolerance = tolerance

    def recover(self, *, retry_unavailable=False, reconcile_flat=None):
        # If any exchange request fails, fail closed: do not allow strategy entries.
        try:
            account_config = self.client.account_config()
            positions = self.client.positions("SWAP")
            orders = self.client.pending_orders("SWAP")
            algo_orders = self.client.pending_algo_orders("conditional")
            if not all(isinstance(rows, list) for rows in (account_config, positions, orders, algo_orders)):
                raise RuntimeError("incomplete exchange snapshot")
            if retry_unavailable:
                keys = [(row["instId"], row["posSide"]) for row in positions]
                if (len(set(keys)) != len(keys)
                        or any(not math.isfinite(float(row["pos"])) for row in positions)):
                    raise RuntimeError("invalid exchange position snapshot")
        except Exception as exc:
            if retry_unavailable:
                raise RuntimeError("exchange snapshot unavailable") from exc
            self._notify(f"CRITICAL: startup recovery failed; trading BLOCKED: {exc}")
            if hasattr(self.store, "block_entries"):
                try:
                    self.store.block_entries("startup_exchange_snapshot_unavailable", {"error": str(exc)})
                except Exception as persist_exc:
                    self._notify(f"CRITICAL: unable to persist recovery latch: {persist_exc}")
            return {"ready": False, "reason": "exchange_snapshot_unavailable"}

        remote_pos = _position_map(positions)
        remote_orders = _orders_map(orders)
        remote_algos = _orders_map(algo_orders)
        local = self.store.load_snapshot() if hasattr(self.store, "load_snapshot") else {
            "positions": {}, "orders": {}
        }
        if (reconcile_flat is not None and not any(remote_pos.values())
                and not remote_orders and not remote_algos and reconcile_flat(local)):
            local = self.store.load_snapshot()
        persisted_latch = local.get("entry_latch")
        unknown_intents = local.get("unknown_intents", {})
        local_pos = local.get("positions", {})
        local_orders = local.get("orders", {})
        terminal = {"filled", "canceled", "cancelled", "rejected", "mmp_canceled", "not_active_on_exchange"}
        unresolved_local_orders = [cid for cid, row in local_orders.items()
                                   if str(row.get("state", "")).lower() not in terminal]
        pos_diff = {}
        for key in set(local_pos) | set(remote_pos):
            a, b = float(local_pos.get(key, 0)), float(remote_pos.get(key, 0))
            if abs(a-b) > self.tolerance:
                pos_diff[key] = {"local": a, "exchange": b}
        local_order_ids = {cid for cid, row in local_orders.items()
                           if str(row.get("state", "")).lower() not in terminal}
        remote_order_ids = set(remote_orders)
        order_diff = {
            "missing_locally": sorted(remote_order_ids-local_order_ids),
            "missing_on_exchange": sorted(local_order_ids-remote_order_ids),
        }
        unprotected = []
        for position in positions or []:
            inst = position.get("instId")
            amount = float(position.get("pos") or 0)
            if not inst or abs(amount) <= self.tolerance:
                continue
            pos_side = position.get("posSide", "net")
            required_side = ("sell" if amount > 0 else "buy") if pos_side == "net" else ("sell" if pos_side == "long" else "buy")
            is_long = amount > 0 if pos_side == "net" else pos_side == "long"
            try:
                mark_price = float(position.get("markPx") or 0)
            except (TypeError, ValueError):
                mark_price = 0
            required_size = abs(amount)
            coverage = 0.0
            for algo in algo_orders or []:
                if (algo.get("instId") != inst or algo.get("side") != required_side
                        or algo.get("state") != "live"
                        or algo.get("posSide", "net") != pos_side):
                    continue
                try:
                    trigger = float(algo.get("slTriggerPx") or 0)
                    size = float(algo.get("sz") or 0)
                except (TypeError, ValueError):
                    continue
                # A live conditional order on the correct side is insufficient if
                # its trigger is already on the wrong side of the current mark.
                direction_valid = (mark_price > 0 and
                                   (trigger < mark_price if is_long else trigger > mark_price))
                if trigger > 0 and size > 0 and direction_valid:
                    coverage += size
            if coverage + self.tolerance < required_size:
                unprotected.append({"instId": inst, "posSide": pos_side,
                                    "required": required_size, "protected": coverage})
        if pos_diff or any(order_diff.values()) or unprotected or unknown_intents or unresolved_local_orders:
            reason = "state_mismatch_operator_review_required"
            if hasattr(self.store, "block_entries"):
                self.store.block_entries(reason, {"positions": pos_diff, "orders": order_diff,
                                                  "unprotected": unprotected,
                                                  "unknown_intents": list(unknown_intents),
                                                  "unresolved_orders": unresolved_local_orders})
            self._notify(
                "CRITICAL: OKX/local state mismatch. Exchange is authoritative.\n"
                + json.dumps({"positions": pos_diff, "orders": order_diff,
                              "unprotected": unprotected,
                              "unknown_intents": list(unknown_intents),
                              "unresolved_orders": unresolved_local_orders}, ensure_ascii=False)
            )
            # Persist exchange snapshot, but require operator review before opening.
            if hasattr(self.store, "replace_exchange_snapshot"):
                self.store.replace_exchange_snapshot(remote_pos, remote_orders, remote_algos)
            return {
                "ready": False, "reason": reason,
                "positions": remote_pos, "orders": remote_orders,
                "algo_orders": remote_algos, "account_config": account_config,
                "position_rows": positions,
            }
        if persisted_latch:
            self._notify("CRITICAL: persistent operator-review latch remains active; trading BLOCKED")
            return {"ready": False, "reason": "persistent_operator_review_latch",
                    "positions": remote_pos, "orders": remote_orders,
                    "algo_orders": remote_algos, "account_config": account_config,
                    "position_rows": positions}
        return {
            "ready": True, "positions": remote_pos, "orders": remote_orders,
            "algo_orders": remote_algos, "account_config": account_config,
            "position_rows": positions,
        }

    def _notify(self, message):
        if self.notifier:
            try:
                self.notifier.send(message)
            except Exception:
                pass
