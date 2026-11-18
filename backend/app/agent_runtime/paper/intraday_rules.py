"""Pure causal-time and snapshot-limit rules for intraday paper execution.

Everything in this module is deterministic and clock-injected: no network, no
database, no process-global state.  ``qualify_quote`` turns a stream of
snapshots into baseline/advance/skip/reset states and ``match_snapshot``
applies the A-share session, tick, price-limit, quantity and activation rules
to one order intent.

Reason codes are part of the engine contract and are intentionally stable.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from app.agent_runtime.paper.contracts import (
    MatchDecision,
    OrderIntent,
    QuoteEvidence,
    QuoteQualification,
    SecurityRules,
)
from app.agent_runtime.paper.money import estimate_fees, money

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
MORNING_START = time(9, 30)
MORNING_END = time(11, 30)
AFTERNOON_START = time(13, 0)
AFTERNOON_END = time(14, 57)

MIN_QUOTE_AGE_SECONDS = Decimal("-2")
MAX_QUOTE_AGE_SECONDS = Decimal("10")

_REASON_NOT_ADVANCED = "quote_not_advanced"
_REASON_NOT_FRESH = "quote_not_fresh"
_REASON_RUNTIME_OUTSIDE = "runtime_outside_trading_session"
_REASON_QUOTE_OUTSIDE = "quote_outside_trading_session"
_REASON_QUOTE_DATE = "quote_market_date_mismatch"
_REASON_QUOTE_AGE = "quote_age_out_of_bounds"


def _require_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _shanghai(value: datetime) -> datetime:
    return _require_aware(value, "datetime").astimezone(SHANGHAI)


def trading_date(value: datetime) -> date:
    """Shanghai calendar date for an aware instant."""
    return _shanghai(value).date()


def is_continuous_trading(value: datetime) -> bool:
    """True inside 09:30<=t<11:30 or 13:00<=t<14:57 Shanghai time."""
    clock = _shanghai(value).time().replace(tzinfo=None)
    return (MORNING_START <= clock < MORNING_END) or (
        AFTERNOON_START <= clock < AFTERNOON_END
    )


def quote_age_seconds(now: datetime, market_at: datetime) -> Decimal:
    """Signed service-judgement age; source clocks may run slightly ahead."""
    _require_aware(now, "now")
    _require_aware(market_at, "market_at")
    delta = now - market_at
    return (
        Decimal(delta.days * 86_400 + delta.seconds)
        + Decimal(delta.microseconds) / Decimal(1_000_000)
    )


def display_age_seconds(now: datetime, market_at: datetime) -> int:
    """Whole-second age for display; audited raw age keeps negative values."""
    raw = quote_age_seconds(now, market_at)
    floored = raw.to_integral_value(rounding=ROUND_FLOOR)
    return int(max(Decimal(0), floored))


def _quote_is_fresh(quote: QuoteEvidence) -> bool:
    return quote.status == "ok" and not quote.stale


def _skip(quote: QuoteEvidence, reason: str) -> QuoteQualification:
    return QuoteQualification(kind="skip", quote=quote, reason=reason)


def _age_is_acceptable(now: datetime, market_at: datetime) -> bool:
    age = quote_age_seconds(now, market_at)
    return MIN_QUOTE_AGE_SECONDS <= age <= MAX_QUOTE_AGE_SECONDS


def qualify_quote(
    previous: QuoteEvidence | None, current: QuoteEvidence, *, now: datetime
) -> QuoteQualification:
    """Classify the latest snapshot relative to the previous accepted quote.

    Only ``advance`` may be matched by :func:`match_snapshot`.  A first quote
    is a baseline; duplicates, out-of-order and non-advancing volumes skip; a
    volume regression rebuilds the baseline and warns; a new trading day also
    clears the baseline.
    """
    _require_aware(now, "now")
    _require_aware(current.market_at, "quote market_at")
    _require_aware(current.received_at, "quote received_at")

    if not _quote_is_fresh(current):
        return _skip(current, _REASON_NOT_FRESH)
    if not is_continuous_trading(now):
        return _skip(current, _REASON_RUNTIME_OUTSIDE)
    if not is_continuous_trading(current.market_at):
        return _skip(current, _REASON_QUOTE_OUTSIDE)
    if trading_date(current.market_at) != trading_date(now):
        return _skip(current, _REASON_QUOTE_DATE)
    if not _age_is_acceptable(now, current.market_at):
        return _skip(current, _REASON_QUOTE_AGE)

    if previous is None:
        return QuoteQualification(kind="baseline", quote=current)

    _require_aware(previous.market_at, "previous quote market_at")
    previous_day = trading_date(previous.market_at)
    current_day = trading_date(current.market_at)
    if current_day != previous_day:
        if current_day < previous_day:
            return _skip(current, "out_of_order")
        # Cross-day snapshots never match; the new day starts a fresh baseline.
        return QuoteQualification(kind="baseline", quote=current)

    if current.market_at == previous.market_at:
        return _skip(current, "duplicate_quote")
    if current.market_at < previous.market_at:
        return _skip(current, "out_of_order")
    if current.volume_shares < previous.volume_shares:
        logger.warning(
            "quote volume regressed for %s: previous=%s current=%s",
            current.stock_code,
            previous.volume_shares,
            current.volume_shares,
        )
        return QuoteQualification(
            kind="reset", quote=current, reason="volume_regression"
        )
    if current.volume_shares == previous.volume_shares:
        return _skip(current, "volume_not_advanced")
    return QuoteQualification(kind="advance", quote=current)


def _on_tick(price: Decimal, tick: Decimal) -> bool:
    if tick <= 0 or not tick.is_finite() or not price.is_finite():
        return False
    try:
        return price % tick == 0
    except InvalidOperation:  # pragma: no cover - defensive
        return False


def _quantity_reason(
    intent: OrderIntent, available_to_sell: int | None
) -> str | None:
    if intent.side == "buy":
        if intent.quantity % 100 != 0:
            return "buy_lot_size"
        return None
    # Sells require explicit T+1/sellable evidence.  A missing input is not
    # evidence that the position is unsellable or sellable; fail closed.
    if available_to_sell is None:
        return "sell_availability_missing"
    if available_to_sell < 0:
        return "sell_availability_missing"
    if intent.quantity > available_to_sell:
        return "sell_exceeds_available"
    if intent.quantity % 100 != 0:
        # Odd lots are only permitted as a one-shot liquidation of the whole
        # explicitly sellable position.  T+1 and reservations are resolved by
        # the caller before it passes ``available_to_sell``.
        if intent.quantity != available_to_sell:
            return "odd_lot_requires_full_position"
    return None


def match_snapshot(
    intent: OrderIntent,
    qualification: QuoteQualification,
    rules: SecurityRules | None,
    *,
    activated_at: datetime,
    now: datetime,
    available_to_sell: int | None = None,
) -> MatchDecision:
    """Decide whether one order intent may fill on the qualified snapshot."""
    _require_aware(now, "now")
    _require_aware(activated_at, "activated_at")

    if not is_continuous_trading(now):
        return MatchDecision(eligible=False, reason=_REASON_RUNTIME_OUTSIDE)
    if rules is None:
        return MatchDecision(eligible=False, reason="rules_missing")
    if not rules.verified:
        return MatchDecision(eligible=False, reason="rules_unverified")
    if rules.stock_code != intent.stock_code:
        return MatchDecision(eligible=False, reason="rules_stock_mismatch")
    if rules.trade_date != trading_date(now):
        return MatchDecision(eligible=False, reason="rules_trade_date_mismatch")
    if not rules.ordinary_equity:
        return MatchDecision(eligible=False, reason="security_not_eligible")
    if rules.suspended:
        return MatchDecision(eligible=False, reason="security_suspended")

    quote = qualification.quote
    if quote.stock_code != intent.stock_code:
        return MatchDecision(eligible=False, reason="quote_stock_mismatch")
    if qualification.kind != "advance":
        return MatchDecision(eligible=False, reason=_REASON_NOT_ADVANCED)
    if not _quote_is_fresh(quote):
        return MatchDecision(eligible=False, reason=_REASON_NOT_FRESH)
    if not is_continuous_trading(quote.market_at):
        return MatchDecision(eligible=False, reason=_REASON_QUOTE_OUTSIDE)
    if trading_date(quote.market_at) != trading_date(now):
        return MatchDecision(eligible=False, reason=_REASON_QUOTE_DATE)
    if not _age_is_acceptable(now, quote.market_at):
        return MatchDecision(eligible=False, reason=_REASON_QUOTE_AGE)
    if quote.received_at <= activated_at:
        return MatchDecision(
            eligible=False, reason="received_before_activation"
        )
    if quote.market_at <= activated_at:
        return MatchDecision(eligible=False, reason="quote_before_activation")

    if not _on_tick(intent.limit_price, rules.tick_size):
        return MatchDecision(eligible=False, reason="limit_price_not_tick")
    if not _on_tick(quote.last_price, rules.tick_size):
        return MatchDecision(eligible=False, reason="quote_price_not_tick")

    price = quote.last_price
    if price > rules.limit_up or price < rules.limit_down:
        return MatchDecision(eligible=False, reason="price_outside_limits")
    if intent.side == "buy" and price >= rules.limit_up:
        return MatchDecision(eligible=False, reason="limit_up_locked")
    if intent.side == "sell" and price <= rules.limit_down:
        return MatchDecision(eligible=False, reason="limit_down_locked")

    quantity_reason = _quantity_reason(intent, available_to_sell)
    if quantity_reason:
        return MatchDecision(eligible=False, reason=quantity_reason)

    if intent.side == "buy" and price > intent.limit_price:
        return MatchDecision(eligible=False, reason="price_not_reached")
    if intent.side == "sell" and price < intent.limit_price:
        return MatchDecision(eligible=False, reason="price_not_reached")

    fill_price = money(price)
    return MatchDecision(
        eligible=True,
        price=fill_price,
        reason=None,
        fees=estimate_fees(intent.side, fill_price, intent.quantity),
    )


__all__ = [
    "SHANGHAI",
    "display_age_seconds",
    "is_continuous_trading",
    "match_snapshot",
    "qualify_quote",
    "quote_age_seconds",
    "trading_date",
]
