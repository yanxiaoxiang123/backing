"""Read-only account valuation for the intraday paper workspace (design 9.1).

The rules implemented here are the authoritative equity contract:

* equity = book cash + receivable + (listed + pending) x latest valuation price;
  reserved cash is already part of book cash and is never deducted twice;
* available cash = book cash - active buy reservations, while receivables are
  never spendable;
* pending bonus shares are economic holdings but never sellable;
* a missing price never becomes zero: the holding's value is withheld, the
  whole point is marked incomplete and the caller keeps the last complete
  observation instead;
* close points may only use a verifiable same-day raw daily close, while
  intraday points use the newest verified quote/close evidence as of ``now``
  (no future-dated daily bar, no network call).

Nothing in this module writes to the database or performs IO.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    AccountFacts,
    HoldingFacts,
    QuoteEvidence,
    hard_accounting_blockers,
)
from app.agent_runtime.paper.intraday_rules import is_continuous_trading
from app.agent_runtime.paper.money import ZERO, money
from app.models.market_data import MarketDailyBar, MarketDataBatch, TradingSession
from app.models.paper_trading import (
    PaperCashEvent,
    PaperEquitySnapshot,
    PaperFill,
    PaperPosition,
    PaperQuoteEvidence,
)
from app.services.market_data import naive_utc

SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE = time(15, 0)
FIVE_MINUTES = timedelta(minutes=5)
DEFAULT_ACCOUNT_ID = "default"
#: A verified calendar gap beyond this window is treated as unknown rather
#: than walking arbitrarily far back through unverified days.
CALENDAR_LOOKBACK_DAYS = 31

__all__ = [
    "CALENDAR_LOOKBACK_DAYS",
    "FIVE_MINUTES",
    "MARKET_CLOSE",
    "PositionValuation",
    "PriceBasis",
    "SHANGHAI",
    "Valuation",
    "bucket_bounds",
    "build_valuation",
    "calendar_exchange",
    "date_bounds",
    "latest_complete_point",
    "previous_trading_day",
    "valuation_version",
    "verified_session",
    "verified_trading_day",
]


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _stored_utc(value: datetime) -> datetime:
    """DB timestamps are naive UTC; never reinterpret them as local time."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _shanghai(value: datetime) -> datetime:
    return _aware_utc(value).astimezone(SHANGHAI)


def _close_at(day: date) -> datetime:
    return datetime.combine(day, MARKET_CLOSE, tzinfo=SHANGHAI).astimezone(
        timezone.utc
    )


def bucket_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Five-minute display bucket in Shanghai, returned as naive UTC bounds."""

    local = _shanghai(now)
    start = local.replace(minute=(local.minute // 5) * 5, second=0, microsecond=0)
    end = start + FIVE_MINUTES
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


def date_bounds(day: date) -> tuple[datetime, datetime]:
    """One Shanghai calendar day returned as naive UTC bounds."""

    start = datetime.combine(day, time.min, tzinfo=SHANGHAI)
    end = start + timedelta(days=1)
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


def day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Shanghai trading-day bounds returned as naive UTC."""

    return date_bounds(_shanghai(now).date())


# ---------------------------------------------------------------------------
# verified trading calendar
# ---------------------------------------------------------------------------


def calendar_exchange(db: Session) -> str | None:
    """Pick one exchange whose verified calendar can gate observations.

    Positions decide the preference; a cash-only account falls back to any
    exchange with persisted calendar evidence.  ``None`` means the calendar is
    unverified, so callers must fail closed.
    """

    exchanges = {
        str(code).partition(".")[0]
        for (code,) in db.query(PaperPosition.stock_code)
        .filter(
            (PaperPosition.quantity > 0)
            | (PaperPosition.pending_quantity > 0)
        )
        .all()
        if "." in str(code)
    }
    preferred = sorted(exchanges)
    for exchange in preferred + ["sh", "sz", "bj"]:
        found = (
            db.query(TradingSession.exchange)
            .filter(TradingSession.exchange == exchange)
            .first()
        )
        if found is not None:
            return exchange
    return None


def previous_trading_day(
    db: Session, *, now: datetime, exchange: str | None = None
) -> date | None:
    """Verified previous trading session, or ``None`` when it is unproven.

    Every intervening calendar day must be present; a missing row is unknown,
    never silently treated as a holiday.  The current day is not required to
    be present for this calculation (a close point recorded on a verified day
    still compares with the prior session).
    """

    resolved = exchange or calendar_exchange(db)
    if resolved is None:
        return None
    day = _shanghai(now).date() - timedelta(days=1)
    for _ in range(CALENDAR_LOOKBACK_DAYS):
        row = db.get(TradingSession, (resolved, day))
        if row is None:
            return None
        if row.is_open:
            return day
        day -= timedelta(days=1)
    return None


def verified_trading_day(
    db: Session, *, now: datetime, exchange: str | None = None
) -> tuple[bool, str | None]:
    """Whether the Shanghai date of ``now`` is a verified open session."""

    resolved = exchange or calendar_exchange(db)
    if resolved is None:
        return False, "trading_calendar_unverified"
    row = db.get(TradingSession, (resolved, _shanghai(now).date()))
    if row is None:
        return False, "trading_calendar_unverified"
    if not row.is_open:
        return False, "non_trading_day"
    return True, None


def verified_session(
    db: Session, *, now: datetime, exchange: str | None = None
) -> tuple[bool, str | None]:
    """Whether ``now`` is inside a verified trading day and continuous session."""

    verified, reason = verified_trading_day(db, now=now, exchange=exchange)
    if not verified:
        return False, reason
    if not is_continuous_trading(now):
        return False, "outside_trading_session"
    return True, None


# ---------------------------------------------------------------------------
# value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PriceBasis:
    price: Decimal | None = None
    at: datetime | None = None
    source: str | None = None
    kind: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class PositionValuation:
    stock_code: str
    holding: HoldingFacts
    listed: int
    pending: int
    economic: int
    reserved: int
    bought_today: int
    sellable: int
    total_cost: Decimal
    avg_cost: Decimal
    basis: PriceBasis
    market_value: Decimal | None
    gross_unrealized_pnl: Decimal | None
    stop_loss_pct: Decimal | None = None


@dataclass(frozen=True)
class Valuation:
    facts: AccountFacts
    positions: list[PositionValuation] = field(default_factory=list)
    cash: Decimal = ZERO
    available_cash: Decimal = ZERO
    reserved_cash: Decimal = ZERO
    receivable: Decimal = ZERO
    market_value: Decimal | None = ZERO
    total_equity: Decimal | None = ZERO
    complete: bool = True
    missing_reasons: tuple[str, ...] = ()
    valuation_at: datetime | None = None
    cumulative_fees: Decimal = ZERO
    dividend_income: Decimal = ZERO


# ---------------------------------------------------------------------------
# price evidence
# ---------------------------------------------------------------------------


def _fact_quote(quotes: dict[str, QuoteEvidence] | None, code: str, now: datetime):
    if not quotes:
        return None
    quote = quotes.get(code)
    if quote is None:
        return None
    if quote.status != "ok" or quote.stale or quote.last_price is None:
        return None
    try:
        market_at = _aware_utc(quote.market_at, "quote.market_at")
    except (TypeError, ValueError):
        return None
    if market_at > now or quote.last_price <= 0:
        return None
    source = f"quote:{quote.vendor}:{quote.source_id}"[:100]
    return PriceBasis(
        price=money(quote.last_price), at=market_at, source=source, kind="quote"
    )


def _persisted_quote(
    db: Session, code: str, now: datetime
) -> PriceBasis | None:
    row = (
        db.query(PaperQuoteEvidence)
        .filter(
            PaperQuoteEvidence.stock_code == code,
            PaperQuoteEvidence.market_at <= naive_utc(now),
            PaperQuoteEvidence.status == "ok",
            PaperQuoteEvidence.stale.is_(False),
            PaperQuoteEvidence.last_price > 0,
        )
        .order_by(
            PaperQuoteEvidence.market_at.desc(), PaperQuoteEvidence.id.desc()
        )
        .first()
    )
    if row is None:
        return None
    return PriceBasis(
        price=money(row.last_price),
        at=_stored_utc(row.market_at),
        source=f"quote:{row.vendor}:{row.source_id}"[:100],
        kind="quote",
    )


def _daily_close(
    db: Session, code: str, now: datetime, *, today_only: bool
) -> PriceBasis | None:
    """Newest raw daily close whose effective close time is not in the future."""

    today = _shanghai(now).date()
    query = (
        db.query(MarketDailyBar, MarketDataBatch)
        .join(
            MarketDataBatch,
            MarketDataBatch.batch_id == MarketDailyBar.batch_id,
        )
        .filter(
            MarketDataBatch.stock_code == code,
            MarketDataBatch.adjustment == "raw",
            MarketDataBatch.observed_at <= naive_utc(now),
            MarketDailyBar.date <= today,
            MarketDailyBar.close > 0,
        )
        .order_by(
            MarketDailyBar.date.desc(),
            MarketDataBatch.observed_at.desc(),
            MarketDataBatch.batch_id.desc(),
        )
        .limit(50)
    )
    for bar, batch in query:
        if today_only and bar.date != today:
            continue
        effective = _close_at(bar.date)
        if effective > now:
            # A persisted daily bar must never be used before its close time.
            continue
        return PriceBasis(
            price=money(bar.close),
            at=effective,
            source=f"daily_close:raw:{batch.batch_id}"[:100],
            kind="daily_close",
        )
    return None


def latest_price_basis(
    db: Session,
    code: str,
    *,
    now: datetime,
    kind: Literal["intraday", "close"],
    quotes: dict[str, QuoteEvidence] | None = None,
) -> PriceBasis:
    """Pick the newest verified price; close points accept only today's close."""

    at = _aware_utc(now)
    close_basis = _daily_close(db, code, at, today_only=kind == "close")
    if kind == "close":
        return close_basis or PriceBasis(reason=f"missing_close:{code}")

    candidates = [
        basis
        for basis in (
            _fact_quote(quotes, code, at),
            _persisted_quote(db, code, at),
            close_basis,
        )
        if basis is not None and basis.price is not None
    ]
    if not candidates:
        return PriceBasis(reason=f"missing_price:{code}")
    # Newest evidence wins; a tie keeps the quote (its timestamp is the trade
    # clock rather than the session close).
    return max(
        candidates,
        key=lambda basis: (basis.at or datetime.min.replace(tzinfo=timezone.utc),
                           basis.kind == "quote"),
    )


# ---------------------------------------------------------------------------
# valuation
# ---------------------------------------------------------------------------


def _position_codes(facts: AccountFacts) -> list[str]:
    return sorted(
        set(facts.listed_positions)
        | set(facts.pending_positions)
        | set(facts.cost_pool)
    )


def build_valuation(
    db: Session,
    facts: AccountFacts,
    *,
    now: datetime,
    kind: Literal["intraday", "close"],
    blockers: Iterable[str] = (),
    quotes: dict[str, QuoteEvidence] | None = None,
    stops: dict[str, Decimal] | None = None,
) -> Valuation:
    """Project the complete account without writing or calling a provider."""

    if not isinstance(facts, AccountFacts):
        raise TypeError("facts must be AccountFacts")
    at = _aware_utc(now)
    if kind not in ("intraday", "close"):
        raise ValueError(f"unsupported valuation kind: {kind!r}")

    reserved_cash = money(sum(facts.active_reservations.values(), ZERO))
    cash = money(facts.cash)
    available_cash = money(max(ZERO, cash - reserved_cash))
    receivable = money(facts.receivable)

    reserved_shares: dict[str, int] = {}
    for _order_id, (code, shares) in facts.active_share_reservations.items():
        reserved_shares[code] = reserved_shares.get(code, 0) + int(shares)

    positions: list[PositionValuation] = []
    missing: list[str] = []
    valuation_times: list[datetime] = []
    for code in _position_codes(facts):
        holding = facts.listed_positions.get(code)
        if holding is None:
            total_cost = money(facts.cost_pool.get(code, ZERO))
            pending = int(facts.pending_positions.get(code, 0))
            holding = HoldingFacts(
                listed_quantity=0,
                pending_quantity=pending,
                total_cost=total_cost,
                avg_cost=(
                    money(total_cost / pending) if pending > 0 else ZERO
                ),
            )
        listed = int(holding.listed_quantity)
        pending = int(holding.pending_quantity)
        economic = listed + pending
        if economic <= 0:
            continue
        total_cost = money(holding.total_cost)
        avg_cost = money(holding.avg_cost)
        bought_today = int(facts.bought_today.get(code, 0))
        frozen = int(reserved_shares.get(code, 0))
        sellable = max(0, listed - bought_today - frozen)
        basis = latest_price_basis(
            db, code, now=at, kind=kind, quotes=quotes
        )
        if basis.price is None:
            missing.append(basis.reason or f"missing_price:{code}")
            market_value = None
            unrealized = None
        else:
            market_value = money(basis.price * economic)
            # The cost pool is authoritative; the rounded average is display-only.
            unrealized = money(market_value - total_cost)
            if basis.at is not None:
                valuation_times.append(basis.at)
        positions.append(
            PositionValuation(
                stock_code=code,
                holding=holding,
                listed=listed,
                pending=pending,
                economic=economic,
                reserved=frozen,
                bought_today=bought_today,
                sellable=sellable,
                total_cost=total_cost,
                avg_cost=avg_cost,
                basis=basis,
                market_value=market_value,
                gross_unrealized_pnl=unrealized,
                stop_loss_pct=(stops or {}).get(code),
            )
        )

    for blocker in hard_accounting_blockers(blockers):
        missing.append(f"accounting_blocker:{blocker}")

    complete = not missing
    market_total = money(
        sum(((p.market_value or ZERO) for p in positions), ZERO)
    )
    if complete:
        total_equity: Decimal | None = money(cash + receivable + market_total)
        reported_market: Decimal | None = market_total
    else:
        total_equity = None
        reported_market = None

    fees = money(
        db.query(
            func.coalesce(
                func.sum(
                    PaperFill.commission
                    + PaperFill.stamp_tax
                    + PaperFill.transfer_fee
                ),
                0,
            )
        ).scalar()
        or 0
    )
    dividends = money(
        db.query(
            func.coalesce(func.sum(PaperCashEvent.amount), 0)
        )
        .filter(PaperCashEvent.event_type == "dividend")
        .scalar()
        or 0
    )
    # Cash settlement moves the receivable into cash; adding the outstanding
    # receivable keeps the shown distribution income continuous, while the
    # linked settlement event never adds the paid cash a second time.
    dividend_income = money(max(ZERO, dividends) + receivable)

    valuation_at = max(valuation_times) if valuation_times else (at if not positions else None)
    return Valuation(
        facts=facts,
        positions=positions,
        cash=cash,
        available_cash=available_cash,
        reserved_cash=reserved_cash,
        receivable=receivable,
        market_value=reported_market,
        total_equity=total_equity,
        complete=complete,
        missing_reasons=tuple(sorted(set(missing))),
        valuation_at=valuation_at,
        cumulative_fees=fees,
        dividend_income=dividend_income,
    )


# ---------------------------------------------------------------------------
# retained observations
# ---------------------------------------------------------------------------


def latest_complete_point(db: Session) -> PaperEquitySnapshot | None:
    return (
        db.query(PaperEquitySnapshot)
        .filter(PaperEquitySnapshot.complete.is_(True))
        .order_by(
            PaperEquitySnapshot.observed_at.desc(), PaperEquitySnapshot.id.desc()
        )
        .first()
    )


def valuation_version(valuation: Valuation) -> str:
    """Stable identity of one observation version (prices and quantities only)."""

    payload = {
        "cash": format(valuation.cash, "f"),
        "receivable": format(valuation.receivable, "f"),
        "complete": valuation.complete,
        "missing": list(valuation.missing_reasons),
        "positions": [
            [
                position.stock_code,
                position.listed,
                position.pending,
                format(position.basis.price, "f")
                if position.basis.price is not None
                else None,
            ]
            for position in valuation.positions
        ],
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
