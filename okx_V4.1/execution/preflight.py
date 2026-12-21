"""Read-only account and public-product gate; never submits an order."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation


def _positive(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return False
    return number.is_finite() and number > 0


def _at_least(value, minimum):
    try:
        amount, floor = Decimal(str(value)), Decimal(str(minimum))
    except (InvalidOperation, TypeError):
        return False
    return amount.is_finite() and floor.is_finite() and amount >= floor > 0


def audit_swap_account(client, inst_ids, *, margin_mode="isolated",
                       expected_position_mode="net_mode"):
    """Return per-product readiness backed by current private OKX responses.

    This is a necessary pre-entry check, not an execution authorization. All
    failures are explicit and each product is independently fail closed.
    """
    if margin_mode not in {"isolated", "cross"}:
        raise ValueError("unsupported margin mode")
    if not inst_ids or len(set(inst_ids)) != len(inst_ids):
        raise ValueError("inst_ids must be nonempty and unique")
    checked = datetime.now(timezone.utc).isoformat()
    config = client.account_config()
    if len(config) != 1 or config[0].get("posMode") != expected_position_mode:
        return {inst: {"ready": False, "reason": "account_position_mode_mismatch",
                       "checked_at_utc": checked} for inst in inst_ids}
    balances = client.balance("USDT")
    if not balances or not any(
        detail.get("ccy") == "USDT" and _positive(detail.get("availBal"))
        for account in balances for detail in account.get("details", [])
    ):
        return {inst: {"ready": False, "reason": "no_available_usdt_balance",
                       "checked_at_utc": checked} for inst in inst_ids}
    result = {}
    for inst in inst_ids:
        row = {"ready": False, "checked_at_utc": checked,
               "source": "OKX public and private account REST"}
        try:
            public = client.instruments("SWAP", inst)
            private = client.account_instruments("SWAP", inst)
            if len(public) != 1 or len(private) != 1:
                row["reason"] = "product_missing_or_not_account_eligible"
            elif public[0].get("instId") != inst or private[0].get("instId") != inst:
                row["reason"] = "instrument_id_mismatch"
            elif any(item.get("state") != "live" for item in (public[0], private[0])):
                row["reason"] = "product_not_live"
            elif any(item.get("ctType") != "linear" or item.get("settleCcy") != "USDT"
                     or item.get("ctValCcy") != inst.split("-")[0]
                     or item.get("ctMult") != "1"
                     or not all(_positive(item.get(key)) for key in
                                ("ctVal", "ctMult", "lotSz", "minSz", "tickSz"))
                     for item in (public[0], private[0])):
                row["reason"] = "unsupported_or_invalid_contract_spec"
            elif any(public[0].get(key) != private[0].get(key) for key in
                     ("ctVal", "ctValCcy", "ctMult", "lotSz", "minSz", "tickSz")):
                row["reason"] = "public_private_spec_mismatch"
            else:
                capacity = client.max_size(inst, margin_mode)
                if len(capacity) != 1 or capacity[0].get("instId") != inst:
                    row["reason"] = "capacity_unavailable"
                elif not _at_least(capacity[0].get("maxBuy"), private[0]["minSz"]) and not _at_least(
                        capacity[0].get("maxSell"), private[0]["minSz"]):
                    row["reason"] = "no_direction_capacity"
                else:
                    row.update(ready=True, reason="ok",
                               can_buy=_at_least(capacity[0].get("maxBuy"), private[0]["minSz"]),
                               can_sell=_at_least(capacity[0].get("maxSell"), private[0]["minSz"]))
        except Exception as exc:
            row["reason"] = f"read_error:{type(exc).__name__}"
        result[inst] = row
    return result
