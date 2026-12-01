"""Build a recovery plan before touching wallets or subscriptions.

The caller (bot.queue_spent_topup_reversal) builds each candidate from
ledger order_shares, so fields are expected -- but a malformed candidate
must fail as a clear ValueError (manual review) rather than a KeyError
or TypeError that aborts the whole reversal with no recorded reason.
"""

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
        try:
            price = int(order["paid"])
            gb = int(order["gb"])
            months = int(order["months"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid paid order: missing or non-numeric paid/gb/months") from None
        if price <= 0 or gb <= 0 or months <= 0:
            raise ValueError("Invalid paid order")
        covered = min(price, outstanding)
        clean = price - covered
        changes.append({
            "order_id": order["id"],
            "action": "reverse_renewal" if order.get("renewal") else "disable",
            "removed_gb": gb,
            "removed_months": months if order.get("renewal") else 0,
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
