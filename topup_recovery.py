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
        volume, kept_price = 0, 0
        if clean:
            if "package_prices" not in order:
                raise ValueError("Historical package prices are required for partial recovery")
            volume, kept_price = max(
                ((gb, cost) for gb, cost in order["package_prices"].items()
                 if 0 < gb < order["gb"] and 0 < cost <= clean),
                default=(0, 0),
            )
        changes.append({
            "order_id": order["id"],
            "action": "resize" if volume else ("reverse_renewal" if order["renewal"] else "disable"),
            "removed_gb": order["gb"] - volume,
            "removed_months": order["months"] if order["renewal"] and not volume else 0,
            "kept_gb": volume,
            "wallet_refund": clean - kept_price,
            "rejected_amount": covered,
        })
        outstanding -= covered
    return {"wallet_debit": wallet_debit, "changes": changes, "outstanding": outstanding}
