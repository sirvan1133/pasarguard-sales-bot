"""Build a recovery plan before touching wallets or subscriptions."""


def plan_topup_recovery(amount: int, balance: int, orders: list[dict]) -> dict:
    if amount <= 0:
        raise ValueError("Rejected top-up amount must be positive")
    wallet_debit = min(amount, max(0, balance))
    outstanding = amount - wallet_debit
    changes = []
    for order in sorted(orders, key=lambda row: row["sequence"], reverse=True):
        if not outstanding:
            break
        price = order["paid"]
        if price <= 0 or order["gb"] <= 0 or order["months"] <= 0:
            raise ValueError("Invalid paid order")
        covered = min(price, outstanding)
        clean = price - covered
        changes.append({
            "order_id": order["id"],
            "action": "reverse_renewal" if order["renewal"] else "disable",
            "removed_gb": order["gb"],
            "removed_months": order["months"] if order["renewal"] else 0,
            "kept_gb": 0,
            "wallet_refund": clean,
            "rejected_amount": covered,
        })
        outstanding -= covered
    return {"wallet_debit": wallet_debit, "changes": changes, "outstanding": outstanding}
