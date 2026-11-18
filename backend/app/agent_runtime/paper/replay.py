"""Legacy paper replay adapter (spec v2 decision 23; US-3.5).

``replay_account`` keeps the historical float-shaped return value for existing
callers, but performs the arithmetic with :class:`~decimal.Decimal` and only
narrows the final projection to float.  It remains a compatibility adapter and
is **not** the accounting source of truth: cash includes fee-inclusive net
events and there is no pending-share/corporate-action awareness.

The authoritative event replay for the intraday ledger lives in
``app.agent_runtime.paper.ledger.replay_paper_ledger``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.agent_runtime.paper.money import ZERO, legacy_money, money


def replay_account(
    initial_cash: float,
    cash_events: list[dict[str, Any]],
    fills: list[dict[str, Any]],
) -> dict[str, Any]:
    """Rebuild ``{cash, positions: {stock_code: {quantity, avg_cost}}}``.

    - initial_cash: legacy initial deposit (never repeated in cash events)
    - cash_events: net cash movements (buy negative, sell/deposit positive)
    - fills: side/price/quantity, used to rebuild the quantity and cost pool
    """
    cash = legacy_money(initial_cash)
    for event in cash_events:
        cash = money(cash + legacy_money(event["amount"]))

    positions: dict[str, dict[str, Decimal | int]] = {}
    for fill in fills:
        quantity = int(fill["quantity"])
        if quantity <= 0:
            continue
        code = str(fill["stock_code"])
        price = legacy_money(fill["price"])
        state = positions.setdefault(code, {"quantity": 0, "total_cost": ZERO})
        listed = int(state["quantity"])
        if fill["side"] == "buy":
            state["quantity"] = listed + quantity
            state["total_cost"] = money(
                state["total_cost"] + money(price * quantity)
            )
        else:
            total_cost = state["total_cost"]
            sold_cost = (
                total_cost
                if quantity >= listed
                else money(total_cost * quantity / listed)
            )
            state["quantity"] = listed - quantity
            state["total_cost"] = money(max(ZERO, total_cost - sold_cost))
            if state["quantity"] <= 0:
                positions.pop(code, None)

    return {
        "cash": float(cash),
        "positions": {
            code: {
                "quantity": int(state["quantity"]),
                "avg_cost": float(money(state["total_cost"] / state["quantity"])),
            }
            for code, state in positions.items()
            if int(state["quantity"]) > 0
        },
    }
