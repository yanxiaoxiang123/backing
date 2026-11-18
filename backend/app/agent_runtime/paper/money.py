"""Decimal-only money handling and the versioned paper fee schedule.

Binary floats never enter execution arithmetic. Legacy daily entry points that
historically accepted floats normalise them to Decimal at their boundary and
convert back explicitly for their old JSON shape.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.agent_runtime.paper.contracts import FEE_VERSION, FeeBreakdown, Q4, economic_fingerprint

COMMISSION_RATE = Decimal("0.00025")
MIN_COMMISSION = Decimal("5.0000")
STAMP_TAX_RATE = Decimal("0.0005")
TRANSFER_FEE_RATE = Decimal("0.00001")

ZERO = Decimal("0.0000")


def money(value: Decimal | str | int) -> Decimal:
    """Normalise a financial value to four decimal places, ROUND_HALF_UP.

    Floats are rejected: callers holding a legacy float must convert it via
    ``str(value)`` at the compatibility boundary so no binary artefact enters
    the ledger. Non-finite values are rejected as well.
    """
    if isinstance(value, bool):
        raise TypeError("money() does not accept bool")
    if isinstance(value, float):
        raise TypeError("money() rejects binary floats; convert via str(value) at the boundary")
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, int):
        decimal_value = Decimal(value)
    elif isinstance(value, str):
        try:
            decimal_value = Decimal(value.strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"invalid decimal value: {value!r}") from exc
    else:
        raise TypeError(f"money() expects Decimal, str or int, got {type(value).__name__}")
    if not decimal_value.is_finite():
        raise ValueError("money() rejects non-finite values")
    return decimal_value.quantize(Q4, rounding=ROUND_HALF_UP)


def legacy_money(value: float | Decimal | str | int | None) -> Decimal:
    """Normalise a historical float/JSON value at a compatibility boundary."""
    if value is None:
        return ZERO
    if isinstance(value, float):
        return money(str(value))
    return money(value)


def estimate_fees(side: str, price: Decimal, quantity: int) -> FeeBreakdown:
    """Versioned A-share fee schedule, rounded half-up to four decimals."""
    if side not in ("buy", "sell"):
        raise ValueError(f"unsupported side: {side!r}")
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    if not isinstance(price, Decimal):
        raise TypeError("price must be a Decimal")
    unit_price = money(price)
    if unit_price <= 0:
        raise ValueError("price must be positive")

    notional = unit_price * quantity
    commission = money(max(notional * COMMISSION_RATE, MIN_COMMISSION))
    transfer_fee = money(notional * TRANSFER_FEE_RATE)
    stamp_tax = money(notional * STAMP_TAX_RATE) if side == "sell" else ZERO
    total = money(commission + transfer_fee + stamp_tax)
    return FeeBreakdown(
        commission=commission,
        stamp_tax=stamp_tax,
        transfer_fee=transfer_fee,
        total=total,
        fee_version=FEE_VERSION,
    )


__all__ = [
    "COMMISSION_RATE",
    "MIN_COMMISSION",
    "STAMP_TAX_RATE",
    "TRANSFER_FEE_RATE",
    "ZERO",
    "economic_fingerprint",
    "estimate_fees",
    "legacy_money",
    "money",
]
