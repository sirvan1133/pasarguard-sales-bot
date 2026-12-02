"""Build a recovery plan before touching wallets or subscriptions.

The caller (bot.queue_spent_topup_reversal) builds each candidate from
ledger order_shares, so fields are expected -- but a malformed candidate
must fail as a clear ValueError (manual review) rather than a KeyError
or TypeError that aborts the whole reversal with no recorded reason.
"""

import math


def plan_topup_recovery(amount: int, balance: int, orders: list[dict]) -> dict:
    if amount <= 0:
        raise ValueError("Rejected top-up amount must be positive")
    wallet_debit = min(amount, max(0, balance))
    outstanding = amount - wallet_debit
    changes = []
    # Normalise "sequence" BEFORE sorting: missing = 0 (oldest), mixed
    # int/str rows would otherwise make sorted() raise TypeError before
    # any row is validated; non-numeric = clear ValueError.
    def _seq(row: dict) -> int:
        try:
            return int(row.get("sequence", 0))
        except (TypeError, ValueError):
            raise ValueError("Invalid order: missing or non-numeric sequence") from None
    for order in sorted(orders, key=_seq, reverse=True):
        if not outstanding:
            break
        is_traffic = bool(order.get("traffic"))
        is_renewal = bool(order.get("renewal")) and not is_traffic
        try:
            price = int(order["paid"])
            gb = int(order["gb"])
            months = float(order["months"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid paid order: missing or non-numeric paid/gb/months") from None
        if math.isnan(months) or math.isinf(months):
            raise ValueError("Invalid paid order: non-finite months")
        if price <= 0 or gb <= 0 or (not is_traffic and months <= 0) or (is_traffic and months < 0):
            raise ValueError("Invalid paid order")
        covered = min(price, outstanding)
        clean = price - covered
        if is_traffic:
            action = "reverse_traffic"
            rem_months = 0
        elif is_renewal:
            action = "reverse_renewal"
            rem_months = int(months) if months == int(months) else months
        else:
            action = "disable"
            rem_months = 0
        changes.append({
            "order_id": order["id"],
            "action": action,
            "removed_gb": gb,
            "removed_months": rem_months,
            "kept_gb": 0,
            # clean is the legitimately-funded share of this order (paid
            # from a different, valid top-up): it is refunded to the user
            # while the whole subscription is disabled. See T1 in
            # test_topup_recovery.py (550k order, 300k fake -> 250k refund).
            "wallet_refund": clean,
            "rejected_amount": covered,
        })
        outstanding -= covered
    return {"wallet_debit": wallet_debit, "changes": changes, "outstanding": outstanding}
