"""Execution evidence adapter for live Tencent snapshots and versioned rules.

The display/data path (``RealtimeService.fetch_quotes``) keeps its existing
``ok/empty/unavailable``, ``stale`` and ``cache_age_ms`` contract.  This module
adds the execution view only:

* prices and accumulated volume are created from the provider's original
  decimal text, never from a binary float;
* every security keeps its own ``market_at`` instead of the batch timestamp;
* trading-day, security-status, tick and price-limit rules are verified from
  persisted market observations and stay absent when any evidence is missing.

Company-action coverage comes from
:func:`app.agent_runtime.paper.corporate_actions.load_corporate_action_bundle`.
A provider or coverage gap still leaves the requested security in
``CorporateActionBundle.missing`` (never "verified empty"), which activation,
risk and matching stages must treat as a hard trading blocker.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    ExecutionFacts,
    QuoteEvidence,
    SecurityRules,
)
from app.agent_runtime.paper.corporate_actions import load_corporate_action_bundle
from app.agent_runtime.paper.intraday_rules import (
    AFTERNOON_END,
    MAX_QUOTE_AGE_SECONDS,
    MORNING_END,
    qualify_quote,
)
from app.agent_runtime.paper.money import money
from app.domain.paper import PaperBuyQuote
from app.domain.stock_codes import normalize_stock_code
from app.models.market_data import (
    MarketDailyBar,
    MarketDataBatch,
    SecurityObservation,
    TradingSession,
)
from app.models.models import Stock
from app.models.paper_trading import PaperAccount
from app.services.market_data import (
    digest,
    naive_utc,
    open_sessions,
    session_statuses,
)
from app.services.realtime_service import (
    STATUS_OK,
    STATUS_UNAVAILABLE,
    FetchResult,
    realtime_service,
)

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
SUPPORTED_PROVIDER = "tencent"
LOTS_TO_SHARES = 100
PRICE_TICK = Decimal("0.01")
PRICE_LIMIT_RULE_VERSION = "paper-price-limits-v1"
PRICE_LIMIT_PCT = Decimal("0.10")
Q2 = Decimal("0.01")
#: Main-board IPOs trade without the usual price-limit band during their first
#: five completed sessions.  Do not invent a 10% band before it is applicable.
IPO_NO_PRICE_LIMIT_COMPLETED_SESSIONS = 5
#: Provider names are the available signal for ST / delisting-arrangement
#: securities.  A missing signal is documented in the report as a limitation.
UNSUPPORTED_NAME_MARKERS = ("ST", "退")


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("execution timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _execution_decimal(value: Any, field: str) -> Decimal:
    """Create an execution Decimal from provider text, rejecting floats."""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{field} must be provider decimal text, not a binary float")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"{field} is not a valid decimal") from exc
    else:
        raise ValueError(f"{field} is missing from the provider snapshot")
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def _market_at(raw: Any) -> datetime:
    if raw is None or str(raw).strip() == "":
        raise ValueError("market_at is missing from the provider snapshot")
    text = str(raw).strip()
    if len(text) == 14 and text.isdigit():
        # Tencent's original provider timestamp: Asia/Shanghai wall clock.
        try:
            parsed = datetime.strptime(text, "%Y%m%d%H%M%S").replace(
                tzinfo=SHANGHAI
            )
        except ValueError as exc:
            raise ValueError("market_at is not a valid provider timestamp") from exc
        return parsed.astimezone(timezone.utc)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("market_at is not an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("market_at must carry the provider's timezone offset")
    return parsed.astimezone(timezone.utc)


def _raw_payload(row: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(row)
    execution = payload.get("execution")
    if isinstance(execution, Mapping):
        payload["execution"] = dict(execution)
    return payload


def normalize_quote(
    row: Mapping[str, Any], *, received_at: datetime, provider: str
) -> QuoteEvidence:
    """Normalise one supported provider row into auditable execution evidence.

    Only a fresh Tencent snapshot is accepted.  Missing bid/ask fields are never
    synthesized, and the raw provider payload is preserved for later review.
    """
    if provider != SUPPORTED_PROVIDER:
        raise ValueError(f"unsupported execution quote provider: {provider!r}")
    if not isinstance(row, Mapping):
        raise ValueError("quote row must be a mapping")

    status = str(row.get("status", "ok"))
    if status != STATUS_OK:
        raise ValueError(f"quote status {status!r} cannot enter execution evidence")
    if bool(row.get("stale", False)):
        raise ValueError("stale quote cannot enter execution evidence")

    execution = row.get("execution")
    if not isinstance(execution, Mapping):
        raise ValueError("provider execution fields are missing from the quote row")

    code_value = row.get("stock_code") or row.get("symbol")
    if not code_value:
        raise ValueError("quote row has no stock code")
    stock_code = normalize_stock_code(str(code_value))

    last_price = money(_execution_decimal(execution.get("last_price"), "last_price"))
    previous_close = money(
        _execution_decimal(execution.get("previous_close"), "previous_close")
    )
    if last_price <= 0 or previous_close <= 0:
        raise ValueError("quote prices must be positive")

    volume_lots = _execution_decimal(execution.get("volume_lots"), "volume_lots")
    if volume_lots < 0 or volume_lots != volume_lots.to_integral_value():
        raise ValueError("provider volume lots must be a non-negative integer")
    volume_shares = int(volume_lots) * LOTS_TO_SHARES

    market_at = _market_at(execution.get("market_at") or row.get("market_at"))
    received = _to_utc(received_at)

    fingerprint_payload = {
        "provider": provider,
        "stock_code": stock_code,
        "market_at": market_at.isoformat(),
        "last_price": format(last_price, "f"),
        "previous_close": format(previous_close, "f"),
        "volume_shares": volume_shares,
    }
    canonical = json.dumps(
        fingerprint_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    source_id = (
        f"{provider}:{stock_code}:{market_at.astimezone(SHANGHAI).isoformat()}:"
        f"{volume_shares}"
    )

    cache_age_ms = row.get("cache_age_ms")
    return QuoteEvidence(
        stock_code=stock_code,
        last_price=last_price,
        previous_close=previous_close,
        volume_shares=volume_shares,
        market_at=market_at,
        received_at=received,
        source_id=source_id,
        vendor=provider,
        fingerprint=fingerprint,
        raw_payload=_raw_payload(row),
        status=STATUS_OK,
        cache_age_ms=int(cache_age_ms) if cache_age_ms is not None else None,
        stale=False,
    )


def _envelope_received_at(result: FetchResult, now: datetime) -> datetime:
    received = result.received_at if result.received_at is not None else result.fetched_at
    if received is not None:
        return datetime.fromtimestamp(float(received), tz=timezone.utc)
    return now - timedelta(milliseconds=max(0, int(result.cache_age_ms or 0)))


def _quotes_from_envelope(
    result: FetchResult, codes: tuple[str, ...], now: datetime
) -> dict[str, QuoteEvidence]:
    if (
        result.status != STATUS_OK
        or result.stale
        or result.provider != SUPPORTED_PROVIDER
    ):
        return {}
    received_at = _envelope_received_at(result, now)
    rows: dict[str, Mapping[str, Any]] = {}
    for row in result.data:
        if not isinstance(row, Mapping):
            continue
        code_value = row.get("stock_code") or row.get("symbol")
        if not code_value:
            continue
        try:
            code = normalize_stock_code(str(code_value))
        except ValueError:
            continue
        rows.setdefault(code, row)

    quotes: dict[str, QuoteEvidence] = {}
    for code in codes:
        row = rows.get(code)
        if row is None:
            continue
        enriched = {
            **row,
            # RealtimeService attaches per-security execution markers; fall
            # back to the envelope only for providers that do not emit them.
            "cache_age_ms": row.get(
                "execution_cache_age_ms", result.cache_age_ms
            ),
            "stale": row.get("execution_stale", result.stale),
            "status": row.get("execution_status", STATUS_OK),
        }
        try:
            quotes[code] = normalize_quote(
                enriched, received_at=received_at, provider=result.provider
            )
        except (TypeError, ValueError):
            # Malformed or missing per-security fields never become evidence.
            continue
    return quotes


def get_buy_quote(
    db: Session, code: str, *, clock: Callable[[], datetime]
) -> PaperBuyQuote:
    """Return a limit-entry suggestion, without touching the order ledger."""
    try:
        result = realtime_service.fetch_quotes([code])
    except Exception:  # provider isolation, as in execution-facts loading
        logger.warning("Order form quote fetch failed", exc_info=True)
        result = None
    observed_at = _to_utc(clock())
    stock_name = db.query(Stock.name).filter(Stock.code == code).scalar()
    if result is None or result.status == STATUS_UNAVAILABLE:
        return PaperBuyQuote(stock_code=code, stock_name=stock_name, reason="quote_provider_unavailable")
    if result.stale:
        return PaperBuyQuote(stock_code=code, stock_name=stock_name, reason="quote_not_fresh")
    if result.provider != SUPPORTED_PROVIDER:
        return PaperBuyQuote(stock_code=code, stock_name=stock_name, reason="quote_provider_unsupported")
    quote = _quotes_from_envelope(result, (code,), observed_at).get(code)
    if quote is None:
        return PaperBuyQuote(stock_code=code, stock_name=stock_name, reason="quote_missing")

    market_name = (quote.raw_payload or {}).get("name")
    qualification = qualify_quote(None, quote, now=observed_at)
    usable_until = None
    if qualification.kind == "baseline":
        local = observed_at.astimezone(SHANGHAI)
        close = MORNING_END if local.hour < 12 else AFTERNOON_END
        session_end = datetime.combine(local.date(), close, tzinfo=SHANGHAI)
        usable_until = min(
            quote.market_at + timedelta(seconds=int(MAX_QUOTE_AGE_SECONDS)), session_end
        )
    return PaperBuyQuote(
        stock_code=code,
        stock_name=stock_name or (market_name if isinstance(market_name, str) else None),
        last_price=quote.last_price,
        change_percent=(quote.last_price / quote.previous_close - 1) * 100,
        market_at=quote.market_at,
        usable_until=usable_until,
        reason=qualification.reason,
    )


def _is_main_board(stock_code: str) -> bool:
    exchange, _, digits = stock_code.partition(".")
    if exchange == "sh":
        return digits.startswith(("600", "601", "603", "605"))
    if exchange == "sz":
        return digits.startswith(("000", "001", "002", "003"))
    return False


def _verified_rules(
    db: Session, stock_code: str, now: datetime
) -> tuple[SecurityRules, int] | None:
    """Build verified rules from persisted observations or return ``None``.

    Every failure path returns ``None``: an unknown calendar, an unsupported
    board, an unknown suspension flag, a missing previous completed session, a
    missing prior close or an unknown ST flag must never become a tradeable rule.
    """
    if not _is_main_board(stock_code):
        return None
    day = now.astimezone(SHANGHAI).date()
    exchange = stock_code.partition(".")[0]

    session = db.get(TradingSession, (exchange, day))
    if session is None or not session.is_open:
        return None

    observation = (
        db.query(SecurityObservation)
        .filter(
            SecurityObservation.stock_code == stock_code,
            SecurityObservation.observed_at <= naive_utc(now),
            SecurityObservation.effective_date <= day,
        )
        .order_by(
            SecurityObservation.observed_at.desc(), SecurityObservation.id.desc()
        )
        .first()
    )
    if observation is None or observation.status != "listed":
        return None
    # Without a verifiable listing date, the IPO no-limit window is unknown.
    if observation.listed_on is None or observation.listed_on > day:
        return None
    # Any known delisting date puts the security outside the first-version
    # ordinary-equity scope (including a pending delisting arrangement).
    if observation.delisted_on is not None:
        return None
    name = (observation.name or "").upper()
    if any(marker in name for marker in UNSUPPORTED_NAME_MARKERS):
        return None

    suspended = session_statuses(
        db, stock_code, day, day, observed_before=now
    ).get(day)
    if suspended is None:
        return None

    try:
        sessions = open_sessions(
            db, exchange, day - timedelta(days=30), day - timedelta(days=1)
        )
    except ValueError:
        return None
    if not sessions:
        return None
    previous_session = sessions[-1]

    # Main-board IPO price limits apply only after the first five completed
    # sessions.  The 30-day calendar window proves maturity for older listings;
    # a listing inside the window is counted exactly from those verified dates.
    if observation.listed_on >= day - timedelta(days=30):
        completed_since_listing = sum(
            1 for session_day in sessions if session_day >= observation.listed_on
        )
        if completed_since_listing <= IPO_NO_PRICE_LIMIT_COMPLETED_SESSIONS:
            return None

    pair = (
        db.query(MarketDailyBar, MarketDataBatch)
        .join(MarketDataBatch, MarketDataBatch.batch_id == MarketDailyBar.batch_id)
        .filter(
            MarketDataBatch.stock_code == stock_code,
            MarketDataBatch.adjustment == "raw",
            MarketDataBatch.observed_at <= naive_utc(now),
            MarketDailyBar.date == previous_session,
        )
        .order_by(
            MarketDataBatch.observed_at.desc(), MarketDataBatch.batch_id.desc()
        )
        .first()
    )
    if pair is None:
        return None
    bar, batch = pair
    if bar.suspended or bar.is_st is not False:
        return None
    previous_close = Decimal(bar.close)
    if not previous_close.is_finite() or previous_close <= 0:
        return None

    limit_up = (previous_close * (Decimal("1") + PRICE_LIMIT_PCT)).quantize(
        Q2, rounding=ROUND_HALF_UP
    )
    limit_down = (previous_close * (Decimal("1") - PRICE_LIMIT_PCT)).quantize(
        Q2, rounding=ROUND_HALF_UP
    )

    calendar_version = digest(
        {
            "exchange": exchange,
            "date": day.isoformat(),
            "is_open": bool(session.is_open),
            "provider": session.provider,
            "observed_at": str(session.observed_at),
            "rule": PRICE_LIMIT_RULE_VERSION,
        }
    )
    status_version = digest(
        {
            "security_checksum": observation.checksum,
            "status": observation.status,
            "name": observation.name,
            "listed_on": str(observation.listed_on),
            "delisted_on": str(observation.delisted_on),
            "suspended": bool(suspended),
            "previous_batch": batch.batch_id,
            "previous_close": format(previous_close, "f"),
            "is_st": bar.is_st,
            "tick": format(PRICE_TICK, "f"),
            "price_limit_rule": PRICE_LIMIT_RULE_VERSION,
        }
    )
    rules = SecurityRules(
        stock_code=stock_code,
        trade_date=day,
        board="main_board",
        ordinary_equity=True,
        suspended=bool(suspended),
        tick_size=PRICE_TICK,
        limit_up=limit_up,
        limit_down=limit_down,
        calendar_evidence_version=calendar_version,
        security_status_version=status_version,
        verified=True,
    )
    return rules, int(bar.volume)


def load_execution_facts(
    db: Session,
    stock_codes: set[str],
    *,
    now: datetime,
    clock: Callable[[], datetime] | None = None,
) -> ExecutionFacts:
    """Collect execution evidence for ``stock_codes`` with network I/O first.

    The provider request happens before any ledger transaction/lock is taken.
    ``observed_at`` is captured **after** the provider request completes (the
    supplied ``clock`` keeps tests deterministic); using the pre-fetch ``now``
    would make a slow fetch look artificially fresh when matching later
    re-checks the evidence age under the lock.
    """
    _to_utc(now)
    codes = tuple(sorted({normalize_stock_code(code) for code in stock_codes}))

    try:
        envelope = realtime_service.fetch_quotes(list(codes))
    except Exception:  # provider isolation: missing quotes must not crash a cycle
        logger.warning("Execution quote fetch failed", exc_info=True)
        envelope = None
    observed_at = _to_utc(clock() if clock is not None else datetime.now(timezone.utc))
    quotes = (
        _quotes_from_envelope(envelope, codes, observed_at) if envelope else {}
    )

    verified_rules: dict[str, SecurityRules] = {}
    prior_volumes: dict[str, int] = {}
    for code in codes:
        loaded = _verified_rules(db, code, observed_at)
        if loaded is None:
            continue
        rule, prior_volume = loaded
        verified_rules[code] = rule
        prior_volumes[code] = prior_volume

    account = (
        db.query(PaperAccount).filter_by(account_id="default").one_or_none()
    )
    try:
        actions = load_corporate_action_bundle(db, set(codes), now=observed_at)
    except Exception:  # provider isolation: missing evidence stays fail-closed
        logger.warning("Corporate-action evidence load failed", exc_info=True)
        actions = CorporateActionBundle(
            missing=frozenset(codes),
            unresolved_reasons=("corporate_action_bundle_failed",),
        )
    return ExecutionFacts(
        account_revision=int(account.revision) if account is not None else 0,
        quotes=quotes,
        rules=verified_rules,
        prior_volumes=prior_volumes,
        actions=actions,
        observed_at=observed_at,
    )


__all__ = [
    "LOTS_TO_SHARES",
    "PRICE_LIMIT_RULE_VERSION",
    "PRICE_TICK",
    "SHANGHAI",
    "SUPPORTED_PROVIDER",
    "load_execution_facts",
    "normalize_quote",
]
