"""Idempotent OMS primitives with timeout resolution and protected entry workflow.

Important: REST calls are synchronous. Unknown order status blocks new entries.
"""
import uuid
import logging
import requests
from decimal import Decimal
from execution.instrument_rules import InstrumentRules
from execution.fill_capture import capture_order_fills


class OrderManager:
    def __init__(self, client, notifier=None, store=None, margin_mode="isolated",
                 position_mode="net", emergency_close=True, ledger=None):
        self.client = client
        self.notifier = notifier
        self.store = store
        self.ledger = ledger
        self.margin_mode = margin_mode
        self.position_mode = position_mode
        self.emergency_close = emergency_close
        self.unknown_orders = set()
        if self.store is not None and hasattr(self.store, "load_snapshot"):
            snapshot = self.store.load_snapshot()
            self.unknown_orders.update(snapshot.get("unknown_intents", {}))
            unresolved = {cid for cid, row in snapshot.get("orders", {}).items()
                          if str(row.get("state", "")).lower() not in
                          {"filled", "canceled", "cancelled", "rejected", "not_active_on_exchange"}}
            if unresolved:
                self.unknown_orders.update(unresolved)
                self.store.block_entries("unresolved_persisted_order_intents", {"orders": sorted(unresolved)})
            if snapshot.get("entry_latch"):
                self.unknown_orders.add("persistent_safety_latch")

    def _mark_unknown(self, cid, payload, reason, details=None):
        self.unknown_orders.add(cid)
        self._notify(f"CRITICAL: {reason} for {payload.get('instId')} {cid}; entries blocked")
        if self.store is not None:
            self.store.record_unknown_intent(
                cid, payload.get("instId", ""), payload.get("side", ""),
                payload.get("sz", ""), reason, details or {},
            )

    def _notify(self, message):
        if self.notifier:
            try:
                if self.notifier.send(message) is False:
                    logging.warning("Trade alert delivery failed")
            except Exception:
                logging.warning("Trade alert delivery failed")

    @staticmethod
    def client_order_id():
        return "qv2" + uuid.uuid4().hex[:29]

    def get_rules(self, inst_id):
        rows = self.client.instruments("SWAP", inst_id)
        if not rows:
            raise RuntimeError(f"Instrument metadata unavailable: {inst_id}")
        row = rows[0]
        if row.get("state") != "live":
            raise RuntimeError(f"Instrument not live: {inst_id} state={row.get('state')}")
        return InstrumentRules(row)

    def resolve_order(self, inst_id, cl_ord_id):
        """After timeout, query by client ID. Never blindly resubmit."""
        try:
            rows = self.client.order(inst_id, cl_ord_id=cl_ord_id)
            if rows:
                # A lookup resolves exchange visibility, not the durable incident.
                # Only explicit operator reconciliation may clear its latch.
                self.unknown_orders.add(cl_ord_id)
                return rows[0]
            return None
        except Exception:
            self.unknown_orders.add(cl_ord_id)
            raise

    def submit_order_idempotent(self, payload):
        cid = payload.get("clOrdId") or self.client_order_id()
        payload["clOrdId"] = cid
        if self.store is not None:
            self.store.save_order_record(cid, payload.get("instId", ""), payload.get("side", ""),
                                         payload.get("sz", ""), "submitting")
        try:
            rows = self.client.place_order(**payload)
            if not rows or any(str(row.get("sCode", "")) != "0" for row in rows):
                self._mark_unknown(cid, payload, "entry submit response not fully successful", {"rows": rows})
                raise RuntimeError(f"Entry submit response unknown for {cid}; entries blocked")
            if self.store is not None:
                try:
                    self.store.save_order_record(cid, payload.get("instId", ""), payload.get("side", ""),
                                                 payload.get("sz", ""), "submitted")
                except Exception as exc:
                    self._mark_unknown(cid, payload, "exchange accepted order but persistence failed",
                                       {"error": str(exc), "response": rows})
                    raise RuntimeError(f"Order accepted but persistence failed for {cid}; entries blocked") from exc
            self.unknown_orders.discard(cid)
            return rows[0]
        except requests.RequestException:
            self._mark_unknown(cid, payload, "entry submission timed out")
            # Do not submit a second order; query original client order id.
            try:
                order = self.resolve_order(payload["instId"], cid)
                if order:
                    return order
            except Exception:
                pass
            raise RuntimeError(f"Order state UNKNOWN for {cid}; new entries must be blocked")
        except Exception:
            raise

    def build_market_entry(self, inst_id, side, target_notional, mark_price):
        rules = self.get_rules(inst_id)
        size = rules.contracts_for_notional(target_notional, mark_price)
        if size <= 0:
            raise ValueError(f"{inst_id}: rounded contracts below minSz/1 contract; signal rejected")
        payload = {
            "instId": inst_id, "tdMode": self.margin_mode,
            "side": side, "ordType": "market", "sz": format(size, "f"),
            "clOrdId": self.client_order_id()
        }
        if self.position_mode == "long_short":
            payload["posSide"] = "long" if side == "buy" else "short"
        return payload, rules

    def place_protected_entry(self, inst_id, side, target_notional, mark_price,
                              stop_trigger_price):
        """Enter, inspect actual fill, then attach exchange-native conditional stop.

        Any stop failure invokes emergency close of the position side. This is a
        best-effort fail-safe; network partitions can still prevent closure.
        """
        if self.unknown_orders or (self.store is not None and self.store.entry_latch()):
            raise RuntimeError("Blocked: unresolved order(s) exist")
        if side not in {"buy", "sell"}:
            raise ValueError("entry side must be buy or sell")
        trigger = Decimal(str(stop_trigger_price))
        reference = Decimal(str(mark_price))
        if not trigger.is_finite() or not reference.is_finite() or reference <= 0:
            raise ValueError("stop trigger and mark price must be finite; mark must be positive")
        if (side == "buy" and trigger >= reference) or (side == "sell" and trigger <= reference):
            raise ValueError("stop trigger must be below mark for a long and above mark for a short")
        payload, rules = self.build_market_entry(inst_id, side, target_notional, mark_price)
        entry = self.submit_order_idempotent(payload)
        cid = payload["clOrdId"]
        order_state = entry.get("state", "")
        # Query again for authoritative cumulative fill details.
        try:
            latest = self.client.order(inst_id, cl_ord_id=cid)
            if latest:
                entry = latest[0]
            else:
                self._mark_unknown(cid, payload, "entry lookup returned no order")
                raise RuntimeError("Entry status unknown; block new orders and reconcile")
        except Exception as exc:
            self._mark_unknown(cid, payload, "entry status lookup failed", {"error": str(exc)})
            self._notify(f"CRITICAL: entry status unknown {inst_id} {cid}: {exc}")
            raise RuntimeError("Entry status unknown; block new orders and reconcile") from exc

        order_state = entry.get("state", "")
        try:
            filled = Decimal(str(entry["accFillSz"]))
            if not filled.is_finite() or filled < 0:
                raise ValueError("invalid accFillSz")
        except Exception as exc:
            self._mark_unknown(cid, payload, "invalid cumulative fill response", {"entry": entry})
            raise RuntimeError("Entry fill unknown; block new orders and reconcile") from exc
        terminal_states = {"filled", "canceled", "cancelled", "rejected"}
        if order_state in ("canceled", "cancelled", "rejected") and filled == 0:
            if self.store is not None:
                self.store.save_order_record(cid, inst_id, side, payload.get("sz", ""), order_state)
            return {"entry": entry, "stop": None, "status": "not_filled"}
        if order_state not in terminal_states and order_state != "partially_filled":
            self._mark_unknown(cid, payload, "entry state or fill is unresolved", {"entry": entry})
            raise RuntimeError("Entry state unresolved; block new orders and reconcile")
        if order_state == "partially_filled":
            try:
                self.client.cancel_order(inst_id, cl_ord_id=cid)
                latest = self.client.order(inst_id, cl_ord_id=cid)
                if not latest or latest[0].get("state") not in {"canceled", "cancelled", "filled"}:
                    raise RuntimeError("partial entry remainder cancellation/final fill not confirmed")
                entry = latest[0]
                order_state = entry.get("state", "")
                filled = Decimal(str(entry["accFillSz"]))
                if (entry.get("state") not in terminal_states or
                        not filled.is_finite() or filled <= 0):
                    raise RuntimeError("post-cancel fill is invalid")
            except Exception as exc:
                self._mark_unknown(cid, payload, "partial entry remainder unresolved", {"error": str(exc)})
                raise RuntimeError("Partial entry unresolved; block new orders and reconcile") from exc
        if filled <= 0 or order_state not in terminal_states:
            self._mark_unknown(cid, payload, "entry fill terminal state is unresolved", {"entry": entry})
            raise RuntimeError("Entry fill unresolved; block new orders and reconcile")
        if self.store is not None:
            try:
                self.store.save_order_record(cid, inst_id, side, payload.get("sz", ""), order_state)
            except Exception as exc:
                # 成交已在交易所发生，持久化失败时仍需立即尝试平仓并保留人工核对锁。
                try:
                    self._mark_unknown(cid, payload, "filled entry terminal persistence failed",
                                       {"error": str(exc)})
                except Exception as persist_exc:
                    self._notify(f"CRITICAL: failed to persist unknown entry state for {cid}: {persist_exc}")
                self._notify(f"CRITICAL: filled entry persistence failed for {inst_id}; emergency close initiated")
                self._emergency_close(inst_id, side)
                raise RuntimeError("Filled entry terminal persistence failed; verify exchange position") from exc
        # Stop quantity must match actual cumulative fill, rounded down to lotSz.
        stop_size = rules.validate_contracts(filled)
        if stop_size <= 0:
            self._emergency_close(inst_id, side)
            raise RuntimeError("Filled size below stop-valid size; emergency close requested")
        stop_side = "sell" if side == "buy" else "buy"
        algo = {
            "instId": inst_id, "tdMode": self.margin_mode,
            "side": stop_side, "ordType": "conditional",
            "sz": format(stop_size, "f"),
            "slTriggerPx": str(rules.normalize_price(stop_trigger_price)),
            "slOrdPx": "-1",
        }
        if self.position_mode == "long_short":
            algo["posSide"] = "long" if side == "buy" else "short"
        try:
            stop_rows = self.client.place_algo_order(**algo)
            if len(stop_rows or []) != 1 or any(str(row.get("sCode", "")) != "0" for row in stop_rows):
                raise RuntimeError(f"Stop algo response not fully successful: {stop_rows}")
            stop = stop_rows[0]
            algo_id = stop.get("algoId")
            if not algo_id:
                raise RuntimeError("Stop algo response missing algoId")
            details_rows = self.client.algo_order(algo_id)
            if not details_rows:
                raise RuntimeError("Stop algo details query returned no order")
            verified = details_rows[0]
            expected = {
                "instId": inst_id, "side": stop_side,
                "posSide": "long" if self.position_mode == "long_short" and side == "buy" else
                           "short" if self.position_mode == "long_short" else "net",
                "sz": format(stop_size, "f"),
                "slTriggerPx": str(rules.normalize_price(stop_trigger_price)),
                "slOrdPx": "-1",
            }
            for key, value in expected.items():
                if key not in verified or (key in {"sz", "slTriggerPx"} and Decimal(str(verified[key])) != Decimal(value)) or (key not in {"sz", "slTriggerPx"} and str(verified[key]) != value):
                    raise RuntimeError(f"Stop algo verification mismatch for {key}")
            if verified.get("state") != "live":
                raise RuntimeError("Stop algo is not live")
            stop = verified
            if self.store is not None:
                self.store.save_algo_record(algo_id, verified)
            if self.ledger is not None:
                try:
                    accounting = self._record_entry_fills(
                        inst_id, cid, payload, target_notional, rules)
                except Exception as exc:
                    self._mark_unknown(cid, payload, "trade ledger reconciliation failed",
                                       {"error": str(exc)})
                    raise RuntimeError("Protected entry accounting incomplete; entries blocked") from exc
            else:
                accounting = None
            self._notify(self._entry_alert(inst_id, side, filled, algo_id, accounting))
            return {"entry": entry, "stop": stop, "status": "protected", "accounting": accounting}
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc).startswith("Protected entry accounting incomplete"):
                raise
            try:
                self._mark_unknown(cid, payload, "stop placement or verification failed", {"error": str(exc)})
            except Exception as persist_exc:
                self._notify(f"CRITICAL: failed to persist unknown stop state for {cid}: {persist_exc}")
            self._notify(f"CRITICAL: STOP NOT PLACED for {inst_id}; emergency close initiated: {exc}")
            self._emergency_close(inst_id, side)
            raise RuntimeError("Stop placement failed; emergency close requested; verify exchange position immediately") from exc

    def _record_entry_fills(self, inst_id, cid, payload, target_notional, rules):
        order, fills = capture_order_fills(self.client, inst_id, cid)
        self._record_ledger_fills(inst_id, cid, payload, target_notional, rules, order, fills)
        marks = self.client.mark_price(inst_id)
        if len(marks) != 1 or marks[0].get("instId") != inst_id:
            raise RuntimeError("mark price unavailable")
        self.ledger.mark(inst_id, marks[0]["markPx"], int(marks[0]["ts"]))
        return self.ledger.order_summary(cid)

    def _record_ledger_fills(self, inst_id, cid, payload, notional, rules, order, fills):
        submitted_at = order.get("cTime")
        if not str(submitted_at).isdigit():
            raise RuntimeError("exchange order creation time is missing")
        self.ledger.record_order(cid, inst_id, payload["side"], payload["sz"],
                                 int(submitted_at), notional)
        for fill in fills:
            self.ledger.record_fill(fill["fill_id"], cid, fill["side"],
                                    fill["contracts"], fill["price"],
                                    fill["fee_usdt"], fill["filled_at_ms"],
                                    rules.ct_val)

    def _entry_alert(self, inst_id, side, filled, algo_id, accounting):
        if accounting is None:
            return f"Verified OKX Demo entry: {inst_id} {side} filled={filled} contracts, stop={algo_id}"
        return (
            f"Verified OKX Demo entry: {inst_id} {side} "
            f"filled={accounting['filled_contracts']} contracts, stop={algo_id}; "
            f"filled notional {accounting['fill_notional_usdt']} USDT, "
            f"fees {accounting['total_fee_usdt']} USDT, "
            f"realized PnL {accounting['realized_pnl']} USDT"
        )

    def _close_alert(self, inst_id, side, contracts, accounting, net):
        if accounting is None:
            return f"Verified OKX Demo close: {inst_id} {side} filled={contracts} contracts"
        parts = [
            f"Verified OKX Demo close: {inst_id} {side} "
            f"filled={accounting['filled_contracts']} contracts",
            f"realized PnL {accounting['realized_pnl']} USDT",
            f"fees {accounting['total_fee_usdt']} USDT",
        ]
        if net is not None:
            parts.append(f"cumulative net PnL {net} USDT")
        return ", ".join(parts)

    def _account_net(self):
        if self.ledger is None:
            return None
        try:
            return self.ledger.snapshot()["totals"]["net_pnl"]
        except Exception:
            return None

    def _block_entries(self, reason, details=None):
        self.unknown_orders.add(reason)
        self._notify(f"CRITICAL: {reason}; entries blocked")
        if self.store is not None:
            self.store.block_entries(reason, details)

    def _net_position(self, inst_id, *, retry_unavailable=False):
        try:
            rows = self.client.positions("SWAP")
            if not isinstance(rows, list):
                raise RuntimeError("incomplete position response")
        except Exception as exc:
            if retry_unavailable:
                raise RuntimeError("exit position snapshot unavailable") from exc
            self._block_entries("close position lookup failed", {"error": str(exc)})
            raise RuntimeError("Close position lookup failed; entries blocked") from exc
        rows = rows or []
        matching = [row for row in rows if row.get("instId") == inst_id]
        if any(str(row.get("posSide") or "net") != "net" for row in matching):
            self._block_entries("close position mode mismatch", {"rows": rows})
            raise RuntimeError("Close position mode mismatch; entries blocked")
        if len(matching) > 1:
            self._block_entries("close position lookup ambiguous", {"rows": rows})
            raise RuntimeError("Close position lookup ambiguous; entries blocked")
        if not matching:
            return None
        try:
            pos = Decimal(str(matching[0].get("pos") or 0))
        except Exception as exc:
            self._block_entries("invalid close position size", {"row": matching[0]})
            raise RuntimeError("Close position size invalid; entries blocked") from exc
        if not pos.is_finite():
            self._block_entries("invalid close position size", {"row": matching[0]})
            raise RuntimeError("Close position size invalid; entries blocked")
        if pos == 0:
            return None
        return {"side": "sell" if pos > 0 else "buy", "contracts": abs(pos)}

    def _submit_close_order(self, payload):
        cid = payload["clOrdId"]
        if self.store is not None:
            self.store.save_order_record(cid, payload.get("instId", ""), payload.get("side", ""),
                                         payload.get("sz", ""), "submitting")
        try:
            rows = self.client.place_order(**payload)
            if not rows or any(str(row.get("sCode", "")) != "0" for row in rows):
                self._mark_unknown(cid, payload, "close submit response not fully successful", {"rows": rows})
                raise RuntimeError(f"Close submit response unknown for {cid}; entries blocked")
            if self.store is not None:
                try:
                    self.store.save_order_record(cid, payload.get("instId", ""), payload.get("side", ""),
                                                 payload.get("sz", ""), "submitted")
                except Exception as exc:
                    self._mark_unknown(cid, payload, "exchange accepted close but persistence failed",
                                       {"error": str(exc), "response": rows})
                    raise RuntimeError(f"Close accepted but persistence failed for {cid}; entries blocked") from exc
            self.unknown_orders.discard(cid)
            return rows[0]
        except requests.RequestException:
            self._mark_unknown(cid, payload, "close submission timed out")
            try:
                order = self.resolve_order(payload["instId"], cid)
                if order:
                    return order
            except Exception:
                pass
            raise RuntimeError(f"Close order state UNKNOWN for {cid}; entries blocked")
        except Exception:
            raise

    def _confirm_terminal_full_fill(self, inst_id, cid, payload, contracts):
        try:
            rows = self.client.order(inst_id, cl_ord_id=cid)
        except Exception as exc:
            self._mark_unknown(cid, payload, "close fill lookup failed", {"error": str(exc)})
            raise RuntimeError("Close fill unknown; block entries and reconcile") from exc
        if len(rows or []) != 1:
            self._mark_unknown(cid, payload, "close fill lookup returned no order")
            raise RuntimeError("Close fill unknown; block entries and reconcile")
        order = rows[0]
        if order.get("instId") != inst_id or order.get("clOrdId") != cid:
            self._mark_unknown(cid, payload, "close order identity mismatch", {"order": order})
            raise RuntimeError("Close order identity mismatch; block entries and reconcile")
        try:
            filled = Decimal(str(order.get("accFillSz", "0")))
        except Exception:
            filled = Decimal("0")
        if str(order.get("state", "")) != "filled" or not filled.is_finite() or filled != contracts:
            self._mark_unknown(cid, payload, "close order not fully filled",
                               {"order": order, "expected": str(contracts)})
            raise RuntimeError("Close order not fully filled; entries blocked; verify exchange position")
        return order

    def _record_close_fills(self, inst_id, cid, payload, rules, mark_price):
        order, fills = capture_order_fills(self.client, inst_id, cid)
        requested_notional = Decimal(str(payload["sz"])) * rules.ct_val * Decimal(str(mark_price))
        self._record_ledger_fills(inst_id, cid, payload, requested_notional, rules, order, fills)
        return self.ledger.order_summary(cid)

    def _confirm_remote_flat(self, inst_id, cid, payload):
        try:
            position = self._net_position(inst_id)
        except RuntimeError:
            raise
        if position is not None:
            self._mark_unknown(cid, payload, "remote position not flat after close",
                               {"remaining": {"side": position["side"],
                                              "contracts": str(position["contracts"])}})
            raise RuntimeError("Remote position not flat after close; entries blocked")

    def _cancel_surviving_algos(self, inst_id):
        try:
            algos = self.client.pending_algo_orders("conditional")
        except Exception as exc:
            self._block_entries("close protective algo lookup failed", {"error": str(exc)})
            raise RuntimeError("Close protective algo lookup failed; entries blocked") from exc
        live = [algo for algo in (algos or [])
                if algo.get("instId") == inst_id and str(algo.get("state", "live")) == "live"]
        if not live:
            return
        if any(not algo.get("algoId") for algo in live):
            self._block_entries("close protective algo missing id", {"algos": live})
            raise RuntimeError("Close protective algo missing id; entries blocked")
        items = [{"algoId": algo.get("algoId"), "instId": inst_id} for algo in live]
        try:
            results = self.client.cancel_algo_order(items)
        except Exception as exc:
            self._block_entries("close protective algo cancel failed", {"error": str(exc)})
            raise RuntimeError("Close protective algo cancel failed; entries blocked") from exc
        if len(results or []) != len(items) or any(str(row.get("sCode", "")) != "0" for row in results):
            self._block_entries("close protective algo cancel unconfirmed", {"results": results})
            raise RuntimeError("Close protective algo cancel unconfirmed; entries blocked")
        try:
            remaining = [algo for algo in self.client.pending_algo_orders("conditional")
                         if algo.get("instId") == inst_id and str(algo.get("state", "live")) == "live"]
        except Exception as exc:
            self._block_entries("close protective algo verify failed", {"error": str(exc)})
            raise RuntimeError("Close protective algo verify failed; entries blocked") from exc
        if remaining:
            self._block_entries("surviving protective algo after close cancel", {"algos": remaining})
            raise RuntimeError("Surviving protective algo after close cancel; entries blocked")
        for algo in live:
            if self.store is not None:
                self.store.save_algo_record(algo["algoId"], {**algo, "state": "canceled"})

    def close_verified_position(self, inst_id, mark_price, *, before_submit=None):
        """Flatten a net-mode swap position and alert only after full verification."""
        if self.position_mode != "net":
            raise ValueError("close_verified_position supports net position mode only")
        reference = Decimal(str(mark_price))
        if not reference.is_finite() or reference <= 0:
            raise ValueError("mark_price must be finite and positive")
        position = self._net_position(inst_id, retry_unavailable=before_submit is not None)
        if position is None:
            if before_submit is not None:
                return {"status": "no_position", "inst_id": inst_id}
            self._cancel_surviving_algos(inst_id)
            if self.store is not None:
                self.store.save_position(f"{inst_id}:net", 0)
            return {"status": "no_position", "inst_id": inst_id}
        side, contracts = position["side"], position["contracts"]
        cid = self.client_order_id()
        payload = {
            "instId": inst_id, "tdMode": self.margin_mode,
            "side": side, "ordType": "market", "sz": format(contracts, "f"),
            "reduceOnly": True, "clOrdId": cid,
        }
        if before_submit is not None and not before_submit():
            raise RuntimeError("exit decision already processed")
        self._submit_close_order(payload)
        order = self._confirm_terminal_full_fill(inst_id, cid, payload, contracts)
        try:
            rules = self.get_rules(inst_id)
        except Exception as exc:
            self._mark_unknown(cid, payload, "close contract metadata unavailable",
                               {"error": str(exc)})
            raise RuntimeError("Close contract metadata unavailable; entries blocked") from exc
        if self.ledger is not None:
            try:
                accounting = self._record_close_fills(inst_id, cid, payload, rules, mark_price)
            except Exception as exc:
                self._mark_unknown(cid, payload, "close trade ledger reconciliation failed",
                                   {"error": str(exc)})
                raise RuntimeError("Verified close accounting incomplete; entries blocked") from exc
        else:
            accounting = None
        self._confirm_remote_flat(inst_id, cid, payload)
        self._cancel_surviving_algos(inst_id)
        if self.store is not None:
            try:
                self.store.save_order_record(cid, inst_id, side, format(contracts, "f"), "filled")
                self.store.save_position(f"{inst_id}:net", 0)
            except Exception as exc:
                self._block_entries("close persistence failed", {"error": str(exc)})
                raise RuntimeError("Close persistence failed; entries blocked") from exc
        net = self._account_net()
        if self.ledger is not None and net is None:
            self._block_entries("close cumulative PnL unavailable")
            raise RuntimeError("Close cumulative PnL unavailable; entries blocked")
        self._notify(self._close_alert(inst_id, side, contracts, accounting, net))
        return {
            "status": "closed", "inst_id": inst_id, "cl_ord_id": cid,
            "order": order, "accounting": accounting, "cumulative_net": net,
        }

    def reconcile_external_flat_position(self, inst_id, prior_contracts, *, confirmed_stop_orders=None):
        """Account for a verified external/stop close, then keep entries latched."""
        if self.ledger is None or self.store is None:
            raise RuntimeError("external close reconciliation requires ledger and store")
        if self._net_position(inst_id) is not None:
            raise RuntimeError("exchange position is not flat")
        snapshot = self.ledger.snapshot()
        ledger_pos = snapshot["positions"].get(inst_id)
        expected = Decimal(str(prior_contracts))
        if (ledger_pos is None or Decimal(str(ledger_pos["size"])) != expected
                or expected == 0):
            raise RuntimeError("local ledger position does not match prior exchange snapshot")
        existing_ids = {fill["fill_id"] for order in snapshot["orders"].values()
                        for fill in order["fills"]}
        last_fill_ts = max((fill["filled_at_ms"] for order in snapshot["orders"].values()
                            if order["instrument"] == inst_id for fill in order["fills"]),
                           default=0)
        raw = self.client.fills(inst_id, limit=100)
        if len(raw) >= 100:
            raise RuntimeError("external fill page may be truncated")
        def fill_id(row):
            return str(row.get("billId") or row.get("fillId") or row.get("tradeId") or "")

        new = [row for row in raw if fill_id(row) not in existing_ids
               and int(row.get("ts") or 0) >= last_fill_ts]
        expected_side = "sell" if expected > 0 else "buy"
        if not new or any(row.get("instId") != inst_id or row.get("side") != expected_side
                          or row.get("feeCcy") != "USDT" or not row.get("ordId")
                          or not fill_id(row) for row in new):
            raise RuntimeError("external close fills are missing or ambiguous")
        if len({fill_id(row) for row in new}) != len(new):
            raise RuntimeError("external close fill IDs are duplicated")
        if confirmed_stop_orders is not None and {str(row["ordId"]) for row in new} != confirmed_stop_orders:
            raise RuntimeError("fills do not belong to the confirmed protective stop")
        quantities = [Decimal(str(row.get("fillSz"))) for row in new]
        if (any(not qty.is_finite() or qty <= 0 for qty in quantities)
                or sum(quantities) != abs(expected)):
            raise RuntimeError("external close fill quantity does not reconcile")
        rules = self.get_rules(inst_id)
        groups = {}
        for row in new:
            groups.setdefault(str(row["ordId"]), []).append(row)
        for order_id, fills in groups.items():
            cid = "external:" + order_id
            first_ts = min(int(row["ts"]) for row in fills)
            total_qty = sum(Decimal(str(row["fillSz"])) for row in fills)
            notional = sum(Decimal(str(row["fillSz"])) * Decimal(str(row["fillPx"]))
                           * rules.ct_val for row in fills)
            self.ledger.record_order(cid, inst_id, expected_side, total_qty,
                                     first_ts, notional)
            for row in sorted(fills, key=lambda item: (int(item["ts"]), fill_id(item))):
                self.ledger.record_fill(fill_id(row), cid, expected_side,
                                        row["fillSz"], row["fillPx"],
                                        -Decimal(str(row["fee"])), int(row["ts"]),
                                        rules.ct_val)
        after = self.ledger.snapshot()
        if after["positions"][inst_id]["size"] != 0:
            raise RuntimeError("external close did not flatten the ledger position")
        self.store.save_position(f"{inst_id}:net", 0)
        self.store.event("external_close_reconciled", {
            "instrument": inst_id, "order_time_source": "first_fill_time",
            "fill_ids": [fill_id(row) for row in new],
        })
        if confirmed_stop_orders is None:
            self._block_entries("external_close_operator_review", {"instrument": inst_id})
        self._notify(
            f"OKX Demo external/stop close reconciled: {inst_id}, "
            f"cumulative net PnL {after['totals']['net_pnl']} USDT, "
            f"total fees {after['totals']['total_fees']} USDT"
        )
        return {"status": "reconciled_flat", "fills": len(new),
                "cumulative_net": after["totals"]["net_pnl"]}

    def _emergency_close(self, inst_id, entry_side):
        if not self.emergency_close:
            self._notify(f"CRITICAL: manual emergency close required for {inst_id}")
            return
        try:
            # close-position closes the net position; in long/short mode specify posSide.
            pos_side = None
            if self.position_mode == "long_short":
                pos_side = "long" if entry_side == "buy" else "short"
            self.client.close_position(inst_id, self.margin_mode, pos_side)
            self._notify(f"Emergency close request submitted for {inst_id}; reconcile actual position")
        except Exception as exc:
            self._notify(f"CRITICAL: emergency close FAILED for {inst_id}: {exc}; manual intervention required")
            raise
