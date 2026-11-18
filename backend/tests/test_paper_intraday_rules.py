"""Pure intraday matching rules: causality, sessions, price limits and fees.

Everything here is deterministic and clock-injected; no network or database.
"""

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.agent_runtime.paper.contracts import (
    OrderIntent,
    QuoteEvidence,
    QuoteQualification,
    SecurityRules,
)
from app.agent_runtime.paper.intraday_rules import (
    match_snapshot,
    qualify_quote,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


def at(hour: int, minute: int, second: int, day: date = date(2026, 11, 17)) -> datetime:
    return datetime(
        day.year, day.month, day.day, hour, minute, second, tzinfo=SHANGHAI
    )


def quote(
    market_at: datetime,
    *,
    volume: int = 100_000,
    last: str = "10.0000",
    previous: str = "9.9000",
    received_at: datetime | None = None,
) -> QuoteEvidence:
    return QuoteEvidence(
        stock_code="sh.600000",
        last_price=Decimal(last),
        previous_close=Decimal(previous),
        volume_shares=volume,
        market_at=market_at,
        received_at=received_at or market_at,
        source_id=f"tencent:sh.600000:{market_at.isoformat()}:{volume}",
        vendor="tencent",
        fingerprint=f"fingerprint-{market_at.isoformat()}-{volume}-{last}",
    )


def rules(**overrides) -> SecurityRules:
    values = {
        "stock_code": "sh.600000",
        "trade_date": date(2026, 11, 17),
        "board": "main_board",
        "ordinary_equity": True,
        "suspended": False,
        "tick_size": Decimal("0.01"),
        "limit_up": Decimal("11.0000"),
        "limit_down": Decimal("9.0000"),
        "calendar_evidence_version": "calendar-v1",
        "security_status_version": "status-v1",
        "verified": True,
    }
    values.update(overrides)
    return SecurityRules(**values)


def intent(*, side: str = "buy", quantity: int = 100, limit: str = "10.0500") -> OrderIntent:
    return OrderIntent(
        stock_code="sh.600000",
        side=side,
        quantity=quantity,
        limit_price=Decimal(limit),
    )


def advance(
    market_at: datetime,
    *,
    volume: int = 100_000,
    last: str = "10.0000",
    received_at: datetime | None = None,
) -> QuoteQualification:
    return QuoteQualification(
        kind="advance",
        quote=quote(
            market_at,
            volume=volume,
            last=last,
            received_at=received_at,
        ),
    )


def test_first_duplicate_out_of_order_reset_and_next_day():
    now = at(10, 0, 10)
    first = quote(at(10, 0, 1), volume=100_000)

    baseline = qualify_quote(None, first, now=now)
    duplicate = qualify_quote(first, quote(at(10, 0, 1), volume=100_000), now=now)
    out_of_order = qualify_quote(first, quote(at(10, 0, 0), volume=100_000), now=now)
    reset = qualify_quote(first, quote(at(10, 0, 3), volume=90_000), now=now)
    next_day_now = at(10, 0, 10, date(2026, 11, 18))
    next_day = qualify_quote(
        first, quote(at(10, 0, 1, date(2026, 11, 18)), volume=100_000), now=next_day_now
    )

    assert baseline.kind == "baseline"
    assert duplicate.kind == "skip" and duplicate.reason == "duplicate_quote"
    assert out_of_order.kind == "skip" and out_of_order.reason == "out_of_order"
    assert reset.kind == "reset" and reset.reason == "volume_regression"
    assert next_day.kind == "baseline"

    activated = at(9, 59, 0)
    for qualification, moment in (
        (baseline, now),
        (duplicate, now),
        (out_of_order, now),
        (reset, now),
        (next_day, next_day_now),
    ):
        decision = match_snapshot(
            intent(),
            qualification,
            rules(trade_date=moment.astimezone(SHANGHAI).date()),
            activated_at=activated,
            now=moment,
        )
        assert decision.eligible is False
        assert decision.price is None


def test_advance_requires_increasing_volume():
    now = at(10, 0, 10)
    first = quote(at(10, 0, 1), volume=100_000)
    same_volume = qualify_quote(first, quote(at(10, 0, 3), volume=100_000), now=now)
    advanced = qualify_quote(first, quote(at(10, 0, 4), volume=100_001), now=now)

    assert same_volume.kind == "skip"
    assert same_volume.reason == "volume_not_advanced"
    assert advanced.kind == "advance"
    assert advanced.reason is None


def test_pre_activation_received_quote_never_matches():
    now = at(10, 0, 10)
    activated_at = at(10, 0, 2)
    qualification = advance(
        at(10, 0, 5),
        received_at=at(10, 0, 1),
    )
    decision = match_snapshot(
        intent(),
        qualification,
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert decision.eligible is False
    assert decision.price is None
    assert decision.reason == "received_before_activation"


def test_touch_limit_uses_snapshot_price():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    buy = match_snapshot(
        intent(side="buy", limit="10.0500"),
        advance(at(10, 0, 5), last="10.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert buy.eligible is True
    assert buy.price == Decimal("10.0000")
    assert buy.reason is None

    sell = match_snapshot(
        intent(side="sell", limit="9.9500"),
        advance(at(10, 0, 5), last="10.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=100,
    )
    assert sell.eligible is True
    assert sell.price == Decimal("10.0000")


def test_limit_locked_and_missing_rules_skip():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    locked_buy = match_snapshot(
        intent(side="buy"),
        advance(at(10, 0, 5), last="11.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert locked_buy.eligible is False
    assert locked_buy.reason == "limit_up_locked"

    locked_sell = match_snapshot(
        intent(side="sell"),
        advance(at(10, 0, 5), last="9.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert locked_sell.eligible is False
    assert locked_sell.reason == "limit_down_locked"

    missing = match_snapshot(
        intent(),
        advance(at(10, 0, 5)),
        None,
        activated_at=activated_at,
        now=now,
    )
    assert missing.eligible is False
    assert missing.reason == "rules_missing"

    unverified = match_snapshot(
        intent(),
        advance(at(10, 0, 5)),
        rules(verified=False, calendar_evidence_version=None, security_status_version=None),
        activated_at=activated_at,
        now=now,
    )
    assert unverified.eligible is False
    assert unverified.reason == "rules_unverified"

    suspended = match_snapshot(
        intent(),
        advance(at(10, 0, 5)),
        rules(suspended=True),
        activated_at=activated_at,
        now=now,
    )
    assert suspended.eligible is False
    assert suspended.reason == "security_suspended"

    outside = match_snapshot(
        intent(),
        advance(at(10, 0, 5), last="12.0000"),
        rules(limit_up=Decimal("11.0000")),
        activated_at=activated_at,
        now=now,
    )
    assert outside.eligible is False
    assert outside.reason == "price_outside_limits"


def test_trade_date_and_stock_must_match_rules():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    prior_day = match_snapshot(
        intent(),
        advance(at(10, 0, 5)),
        rules(trade_date=date(2026, 11, 16)),
        activated_at=activated_at,
        now=now,
    )
    assert prior_day.reason == "rules_trade_date_mismatch"

    other_stock = match_snapshot(
        intent(),
        advance(at(10, 0, 5)),
        rules(stock_code="sh.600001"),
        activated_at=activated_at,
        now=now,
    )
    assert other_stock.reason == "rules_stock_mismatch"


def test_fee_schedule():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    buy = match_snapshot(
        intent(side="buy"),
        advance(at(10, 0, 5), last="10.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert buy.eligible is True
    assert buy.fees is not None
    assert buy.fees.commission == Decimal("5.0000")
    assert buy.fees.transfer_fee == Decimal("0.0100")
    assert buy.fees.stamp_tax == Decimal("0.0000")
    assert buy.fees.total == Decimal("5.0100")

    sell = match_snapshot(
        intent(side="sell", limit="9.9500"),
        advance(at(10, 0, 5), last="10.0000"),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=100,
    )
    assert sell.eligible is True
    assert sell.fees is not None
    assert sell.fees.commission == Decimal("5.0000")
    assert sell.fees.transfer_fee == Decimal("0.0100")
    assert sell.fees.stamp_tax == Decimal("0.5000")
    assert sell.fees.total == Decimal("5.5100")


def test_limit_and_quote_prices_must_be_tick_aligned():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    bad_limit = match_snapshot(
        intent(limit="10.0050"),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert bad_limit.eligible is False
    assert bad_limit.reason == "limit_price_not_tick"

    bad_quote = match_snapshot(
        intent(),
        advance(at(10, 0, 5), last="10.0050"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert bad_quote.eligible is False
    assert bad_quote.reason == "quote_price_not_tick"


def test_quantity_rules_and_explicit_sellable_input():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    bad_buy = match_snapshot(
        intent(side="buy", quantity=150),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert bad_buy.reason == "buy_lot_size"

    odd_lot_without_sellable = match_snapshot(
        intent(side="sell", quantity=150),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert odd_lot_without_sellable.reason == "sell_availability_missing"

    full_liquidation = match_snapshot(
        intent(side="sell", quantity=150, limit="9.9500"),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=150,
    )
    assert full_liquidation.eligible is True

    exceeds = match_snapshot(
        intent(side="sell", quantity=200),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=150,
    )
    assert exceeds.eligible is False
    assert exceeds.reason == "sell_exceeds_available"


def test_sell_requires_availability_evidence():
    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    # A normal 100-share sell has no availability evidence: reject instead of
    # assuming the position exists and is T+1 sellable.
    no_evidence = match_snapshot(
        intent(side="sell", quantity=100, limit="9.9500"),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert no_evidence.eligible is False
    assert no_evidence.reason == "sell_availability_missing"

    insufficient = match_snapshot(
        intent(side="sell", quantity=100, limit="9.9500"),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=50,
    )
    assert insufficient.eligible is False
    assert insufficient.reason == "sell_exceeds_available"

    negative = match_snapshot(
        intent(side="sell", quantity=100, limit="9.9500"),
        advance(at(10, 0, 5)),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=-1,
    )
    assert negative.eligible is False
    assert negative.reason == "sell_availability_missing"


def test_runtime_clock_outside_session_never_matches():
    now = at(11, 30, 0)
    qualification = advance(at(11, 29, 55))
    decision = match_snapshot(
        intent(),
        qualification,
        rules(),
        activated_at=at(9, 59, 0),
        now=now,
    )
    assert decision.eligible is False
    assert decision.reason == "runtime_outside_trading_session"


def test_price_not_reached_never_fills_buy_or_sell():
    """A snapshot that has not reached the limit waits, for both sides."""

    now = at(10, 0, 10)
    activated_at = at(9, 59, 0)

    buy = match_snapshot(
        intent(side="buy", limit="10.0000"),
        advance(at(10, 0, 5), last="10.0100"),
        rules(),
        activated_at=activated_at,
        now=now,
    )
    assert buy.eligible is False
    assert buy.price is None
    assert buy.reason == "price_not_reached"

    sell = match_snapshot(
        intent(side="sell", limit="10.0000"),
        advance(at(10, 0, 5), last="9.9900"),
        rules(),
        activated_at=activated_at,
        now=now,
        available_to_sell=100,
    )
    assert sell.eligible is False
    assert sell.price is None
    assert sell.reason == "price_not_reached"
