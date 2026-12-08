"""Complete paper account projections and stable record queries (Task 10).

Two contracts live here:

* read-only projections (``get_paper_summary`` / ``get_paper_positions``) that
  never write, never bump the account revision and never reach a provider;
* ``record_equity_snapshot`` which appends at most one same-version observation
  per five-minute bucket and appends revised close points without rewriting
  evidence (and without ever generating a fill);
* cursor-paginated record pages whose cursor carries the resource, the filter
  fingerprint and a stable ordering key, so equal timestamps neither duplicate
  nor disappear across pages.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    ExecutionFacts,
    hard_accounting_blockers,
)
from app.agent_runtime.paper.control import read_engine_health
from app.agent_runtime.paper.errors import (
    PaperFilterInvalid,
    PaperRecordCursorInvalid,
)
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.money import ZERO, money
from app.agent_runtime.paper.risk_settings import get_risk_settings
from app.agent_runtime.paper.valuation import (
    SHANGHAI,
    bucket_bounds,
    build_valuation,
    date_bounds,
    day_bounds,
    latest_complete_point,
    previous_trading_day,
    valuation_version,
)
from app.domain.paper import (
    EquityPointView,
    OrderView,
    PaperPositionView,
    PaperRecordFilters,
    PaperRecordPage,
    PaperSummaryView,
)
from app.models.models import Stock
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateEntitlement,
    PaperEquitySnapshot,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
)
from app.services.market_data import naive_utc

MATCHING_MODEL = "snapshot-limit-v1"
TAX_DISCLOSURE = "扣交易费用、未模拟红利差异税"
DEFAULT_ACCOUNT_ID = "default"
RETURN_QUANTUM = Decimal("0.00000001")

RecordKind = Literal["orders", "fills", "cash-events", "corporate-actions", "equity"]

_RESOURCE_KEYS = {
    "orders": "orders",
    "fills": "fills",
    "cash-events": "cash_events",
    "corporate-actions": "corporate_actions",
    "equity": "points",
}
__all__ = [
    "MATCHING_MODEL",
    "TAX_DISCLOSURE",
    "get_paper_positions",
    "get_paper_summary",
    "legacy_projection_incompatibility",
    "list_paper_records",
    "record_equity_snapshot",
]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("paper query timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _stored_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _date_start_utc(day: date) -> datetime:
    start = datetime.combine(day, time.min, tzinfo=SHANGHAI)
    return start.astimezone(timezone.utc).replace(tzinfo=None)


def _date_end_utc(day: date) -> datetime:
    start = datetime.combine(day, time.min, tzinfo=SHANGHAI)
    return (start + timedelta(days=1)).astimezone(timezone.utc).replace(
        tzinfo=None
    )


def _rate(value: Decimal) -> Decimal:
    return value.quantize(RETURN_QUANTUM, rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# read-only projections
# ---------------------------------------------------------------------------


def _position_views(db: Session, valuation) -> list[PaperPositionView]:
    codes = [position.stock_code for position in valuation.positions]
    if not codes:
        return []
    names = dict(db.query(Stock.code, Stock.name).filter(Stock.code.in_(codes)).all())
    return [
        _position_view(position, names.get(position.stock_code), valuation.total_equity)
        for position in valuation.positions
    ]


def _position_view(position, name: str | None, total_equity: Decimal | None) -> PaperPositionView:
    basis = position.basis
    return PaperPositionView(
        stock_code=position.stock_code,
        listed_quantity=position.listed,
        pending_quantity=position.pending,
        economic_quantity=position.economic,
        sellable_quantity=position.sellable,
        reserved_quantity=position.reserved,
        total_cost=position.total_cost,
        avg_cost=position.avg_cost,
        market_value=position.market_value,
        valuation_price=basis.price,
        valuation_at=basis.at,
        gross_unrealized_pnl=position.gross_unrealized_pnl,
        missing_price_reason=(
            None if basis.price is not None else basis.reason
        ),
        stop_loss_pct=position.stop_loss_pct,
        stock_name=name,
        unrealized_return=(
            _rate(position.gross_unrealized_pnl / position.total_cost)
            if position.gross_unrealized_pnl is not None and position.total_cost > 0
            else None
        ),
        equity_weight=(
            _rate(position.market_value / total_equity)
            if position.market_value is not None and total_equity is not None and total_equity > 0
            else None
        ),
    )


def _valuation_for(db: Session, *, now: datetime, kind: str = "intraday", facts=None, quotes=None):
    facts = facts or read_account_facts(db, now=now)
    health = read_engine_health(db)
    settings = get_risk_settings(db)
    return (
        build_valuation(
            db,
            facts,
            now=now,
            kind=kind,  # type: ignore[arg-type]
            blockers=health.accounting_blockers,
            quotes=quotes,
            stops=settings.stops,
        ),
        health,
        settings,
    )


def _daily_comparison(
    db: Session,
    *,
    total_equity: Decimal | None,
    complete: bool,
    at: datetime,
) -> tuple[Decimal | None, Decimal | None, str | None, PaperEquitySnapshot | None]:
    """Compare against the verified previous trading day's complete close.

    Only a complete ``daily_close`` observation on the calendar's previous open
    session qualifies.  An older complete point is never reused as "today's"
    benchmark, so a missing previous close yields ``None`` plus a reason
    instead of a multi-day return.
    """

    if not complete or total_equity is None:
        return None, None, "valuation_incomplete", None
    previous = previous_trading_day(db, now=at)
    if previous is None:
        return None, None, "previous_complete_close_missing", None
    start, end = date_bounds(previous)
    benchmark = (
        db.query(PaperEquitySnapshot)
        .filter(
            PaperEquitySnapshot.kind == "daily_close",
            PaperEquitySnapshot.complete.is_(True),
            PaperEquitySnapshot.observed_at >= start,
            PaperEquitySnapshot.observed_at < end,
        )
        .order_by(
            PaperEquitySnapshot.observed_at.desc(),
            PaperEquitySnapshot.id.desc(),
        )
        .first()
    )
    if benchmark is None:
        return None, None, "previous_complete_close_missing", None
    benchmark_equity = money(benchmark.total_equity)
    pnl = money(total_equity - benchmark_equity)
    if benchmark_equity <= 0:
        return pnl, None, "benchmark_equity_non_positive", benchmark
    return pnl, _rate(pnl / benchmark_equity), None, benchmark


def _position_pnl(valuation) -> Decimal | None:
    if not valuation.complete:
        return None
    return money(
        sum(
            (position.gross_unrealized_pnl or ZERO)
            for position in valuation.positions
        )
    )


def get_paper_positions(db: Session, *, now: datetime) -> list[PaperPositionView]:
    at = _aware_utc(now)
    valuation, _health, _settings = _valuation_for(db, now=at)
    return _position_views(db, valuation)


def get_paper_summary(db: Session, *, now: datetime) -> PaperSummaryView:
    at = _aware_utc(now)
    valuation, health, settings = _valuation_for(db, now=at)
    daily_pnl, daily_return, daily_reason, benchmark = _daily_comparison(
        db,
        total_equity=valuation.total_equity,
        complete=valuation.complete,
        at=at,
    )
    last_complete = latest_complete_point(db)
    net_pnl = (
        money(valuation.total_equity - valuation.facts.initial_cash)
        if valuation.total_equity is not None
        else None
    )
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    return PaperSummaryView(
        account_id=valuation.facts.account_id,
        execution_mode=(
            account.execution_mode if account is not None else "daily_open"
        ),
        paused=bool(account.paused) if account is not None else False,
        blockers=sorted(set(health.accounting_blockers)),
        settings_version=int(settings.version),
        matching_model=MATCHING_MODEL,
        tax_disclosure=TAX_DISCLOSURE,
        engine=health,
        cash=valuation.cash,
        available_cash=valuation.available_cash,
        reserved_cash=valuation.reserved_cash,
        initial_cash=valuation.facts.initial_cash,
        receivable=valuation.receivable,
        market_value=valuation.market_value,
        total_equity=valuation.total_equity,
        net_pnl=net_pnl,
        position_pnl=_position_pnl(valuation),
        cumulative_fees=valuation.cumulative_fees,
        dividend_income=valuation.dividend_income,
        positions=_position_views(db, valuation),
        complete=valuation.complete,
        valuation_at=valuation.valuation_at,
        missing_reason=(
            ";".join(valuation.missing_reasons)
            if valuation.missing_reasons
            else None
        ),
        last_complete_equity=(
            money(last_complete.total_equity) if last_complete is not None else None
        ),
        last_complete_at=_stored_utc(
            last_complete.observed_at if last_complete is not None else None
        ),
        benchmark_available=benchmark is not None,
        benchmark_equity=(
            money(benchmark.total_equity) if benchmark is not None else None
        ),
        benchmark_at=_stored_utc(
            benchmark.observed_at if benchmark is not None else None
        ),
        daily_pnl=daily_pnl,
        daily_return=daily_return,
        daily_pnl_reason=daily_reason,
    )


def legacy_projection_incompatibility(db: Session, *, now: datetime) -> list[str]:
    """Reasons the legacy account/attribution shapes would silently drop assets."""

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        return []
    at = _aware_utc(now)
    facts = read_account_facts(db, now=at)
    reasons: list[str] = []
    if account.execution_mode != "daily_open":
        reasons.append(f"execution_mode:{account.execution_mode}")
    if facts.receivable > 0:
        reasons.append("receivable")
    if facts.pending_positions or any(
        int(holding.pending_quantity) > 0
        for holding in facts.listed_positions.values()
    ):
        reasons.append("pending_shares")
    hard = hard_accounting_blockers(read_engine_health(db).accounting_blockers)
    if hard:
        reasons.append("incomplete_valuation")
    return reasons


# ---------------------------------------------------------------------------
# equity observations
# ---------------------------------------------------------------------------


def _row_version(row: PaperEquitySnapshot) -> str | None:
    payload = row.source_ids_json
    if not isinstance(payload, dict):
        return None
    version = payload.get("version")
    return str(version) if version else None


def _point_view(db: Session, row: PaperEquitySnapshot) -> EquityPointView:
    observed = _stored_utc(row.observed_at)
    assert observed is not None
    daily_pnl, daily_return, daily_reason, _benchmark = _daily_comparison(
        db,
        total_equity=money(row.total_equity) if row.complete else None,
        complete=bool(row.complete),
        at=observed,
    )
    complete = bool(row.complete)
    return EquityPointView(
        observed_at=observed,
        kind="intraday" if row.kind == "intraday" else "daily_close",
        # An incomplete row stores a partial sum for audit only; the public
        # projection must expose "unknown" instead of that number.
        total_equity=money(row.total_equity) if complete else None,
        complete=complete,
        valuation_source=row.valuation_source,
        missing_reason=row.missing_reason,
        cash=money(row.cash),
        receivable=money(row.receivable),
        market_value=money(row.market_value) if complete else None,
        valuation_at=_stored_utc(row.valuation_at),
        daily_pnl=daily_pnl,
        daily_return=daily_return,
        daily_return_reason=daily_reason,
    )


def _free_observation_time(
    rows: list[PaperEquitySnapshot],
    *,
    preferred: datetime,
    start: datetime,
    end: datetime,
) -> datetime:
    used = {row.observed_at for row in rows}
    candidate = min(max(preferred, start), end - timedelta(microseconds=1))
    while candidate in used:
        candidate += timedelta(microseconds=1000)
        if candidate >= end:
            raise ValueError("equity observation window has no free timestamp")
    return candidate


def record_equity_snapshot(
    db: Session,
    *,
    facts: ExecutionFacts | None,
    kind: Literal["intraday", "close"],
    now: datetime,
) -> EquityPointView:
    """Append one valuation observation; never writes trades or bumps revision.

    ``intraday`` keeps at most one same-version point per Shanghai five-minute
    bucket (a different version is appended as a revision).  ``close`` uses
    only the verifiable same-day raw daily close and appends corrections,
    preserving every previously recorded point.
    """

    if not isinstance(facts, ExecutionFacts) and not (facts is None and kind == "close"):
        raise TypeError("facts must be ExecutionFacts (only close permits None)")
    if kind not in ("intraday", "close"):
        raise ValueError(f"unsupported equity kind: {kind!r}")
    at = _aware_utc(now)
    health = read_engine_health(db)
    settings = get_risk_settings(db)
    valuation = build_valuation(
        db,
        read_account_facts(db, now=at),
        now=at,
        kind=kind,
        blockers=health.accounting_blockers,
        quotes=facts.quotes if facts else None,
        stops=settings.stops,
    )
    version = valuation_version(valuation)
    stored_kind = "intraday" if kind == "intraday" else "daily_close"
    if kind == "intraday":
        start, end = bucket_bounds(at)
    else:
        start, end = day_bounds(at)

    rows = (
        db.query(PaperEquitySnapshot)
        .filter(
            PaperEquitySnapshot.account_id == valuation.facts.account_id,
            PaperEquitySnapshot.kind == stored_kind,
            PaperEquitySnapshot.observed_at >= start,
            PaperEquitySnapshot.observed_at < end,
        )
        .order_by(PaperEquitySnapshot.observed_at.asc())
        .all()
    )
    for row in rows:
        if _row_version(row) == version:
            # The same valuation version is already recorded in this bucket.
            return _point_view(db, row)

    observed_at = _free_observation_time(
        rows, preferred=naive_utc(at), start=start, end=end
    )
    stored_market = valuation.market_value
    if stored_market is None:
        # Never pretend a missing holding is worth zero: the partial sum is
        # stored only on an explicitly incomplete point, which is never used
        # for returns or as a benchmark.
        stored_market = money(
            sum(
                (position.market_value or ZERO)
                for position in valuation.positions
            )
        )
    stored_equity = valuation.total_equity
    if stored_equity is None:
        stored_equity = money(
            valuation.cash + valuation.receivable + stored_market
        )
    prices = {
        position.stock_code: {
            "price": (
                format(position.basis.price, "f")
                if position.basis.price is not None
                else None
            ),
            "at": (
                position.basis.at.isoformat()
                if position.basis.at is not None
                else None
            ),
            "source": position.basis.source,
            "reason": position.basis.reason,
        }
        for position in valuation.positions
    }
    sources = ";".join(
        sorted(
            {
                position.basis.source
                for position in valuation.positions
                if position.basis.source
            }
        )
    )[:100]
    if kind == "close" and not valuation.complete:
        # A close point without a verifiable same-day daily close is stored
        # only as an explicitly unverified observation, never as a benchmark.
        valuation_source = (
            "unverified_close:" + (sources or "missing_daily_close")
        )[:100]
    else:
        valuation_source = sources or "cash_only"
    row = PaperEquitySnapshot(
        account_id=valuation.facts.account_id,
        kind=stored_kind,
        observed_at=observed_at,
        valuation_at=(
            naive_utc(valuation.valuation_at)
            if valuation.valuation_at is not None
            else None
        ),
        cash=valuation.cash,
        receivable=valuation.receivable,
        market_value=stored_market,
        total_equity=stored_equity,
        complete=valuation.complete,
        valuation_source=valuation_source,
        missing_reason=(
            ";".join(valuation.missing_reasons)
            if valuation.missing_reasons
            else None
        ),
        source_ids_json={
            "version": version,
            "matching_model": MATCHING_MODEL,
            "prices": prices,
        },
    )
    db.add(row)
    db.flush()
    return _point_view(db, row)


# ---------------------------------------------------------------------------
# record queries: cursors, filters and pages
# ---------------------------------------------------------------------------


def _filter_fingerprint(filters: PaperRecordFilters) -> str:
    payload = {
        "source": filters.source,
        "mode": filters.mode,
        "status": filters.status,
        "date_from": (
            filters.date_from.isoformat() if filters.date_from else None
        ),
        "date_to": filters.date_to.isoformat() if filters.date_to else None,
        "order_id": filters.order_id,
    }
    if filters.stock_code is not None:
        payload["stock_code"] = filters.stock_code
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _encode_cursor(kind: str, fingerprint: str, key: list[Any]) -> str:
    payload = {"v": 1, "kind": kind, "fp": fingerprint, "key": key}
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(
    cursor: str, *, kind: str, fingerprint: str
) -> list[Any] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, binascii.Error, json.JSONDecodeError) as exc:
        raise PaperRecordCursorInvalid("invalid_cursor") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise PaperRecordCursorInvalid("invalid_cursor")
    if payload.get("kind") != kind:
        raise PaperRecordCursorInvalid(
            "cursor belongs to another paper resource"
        )
    if payload.get("fp") != fingerprint:
        raise PaperRecordCursorInvalid(
            "cursor belongs to a different paper record filter"
        )
    key = payload.get("key")
    if not isinstance(key, list) or not key:
        raise PaperRecordCursorInvalid("invalid_cursor")
    if kind in ("orders", "fills", "corporate-actions"):
        valid = len(key) == 1 and isinstance(key[0], int) and not isinstance(key[0], bool)
    elif kind == "cash-events":
        valid = (
            len(key) == 2
            and all(isinstance(part, int) and not isinstance(part, bool) for part in key)
        )
    else:  # equity: (observed_at ISO string, id)
        valid = (
            len(key) == 2
            and isinstance(key[0], str)
            and isinstance(key[1], int)
            and not isinstance(key[1], bool)
        )
    if not valid:
        raise PaperRecordCursorInvalid("invalid_cursor")
    return key


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError("limit must be an integer between 1 and 100")
    if limit < 1 or limit > 100:
        raise ValueError("limit must be between 1 and 100")
    return limit


def _order_view(db: Session, row: PaperOrder, authorization_id: int | None) -> OrderView:
    return OrderView(
        order_id=row.order_id,
        source=row.source,
        execution_mode=row.execution_mode,
        status=row.status,
        stock_code=row.stock_code,
        side=row.side,
        quantity=int(row.quantity),
        limit_price=money(row.limit_price) if row.limit_price is not None else None,
        valid_until=_stored_utc(row.expires_at),
        economic_fingerprint=row.request_fingerprint,
        authorization_id=authorization_id,
        run_id=row.run_id,
        approval_id=row.approval_id,
        risk_artifact_id=row.risk_artifact_id,
        target_trade_date=row.target_trade_date,
        trigger_note=row.trigger_note,
        created_at=_stored_utc(row.created_at),
        activated_at=_stored_utc(row.activated_at),
        expires_at=_stored_utc(row.expires_at),
    )


def _fill_record(fill: PaperFill, order: PaperOrder) -> dict[str, Any]:
    total_fees = money(
        money(fill.commission) + money(fill.stamp_tax) + money(fill.transfer_fee)
    )
    return {
        "id": int(fill.id),
        "order_id": fill.order_id,
        "stock_code": order.stock_code,
        "side": order.side,
        "source": order.source,
        "execution_mode": order.execution_mode,
        "trade_date": fill.trade_date,
        "price": format(money(fill.price), "f"),
        "quantity": int(fill.quantity),
        "commission": format(money(fill.commission), "f"),
        "stamp_tax": format(money(fill.stamp_tax), "f"),
        "transfer_fee": format(money(fill.transfer_fee), "f"),
        "total_fees": format(total_fees, "f"),
        "ledger_seq": fill.ledger_seq,
        "authorization_id": fill.authorization_id,
        "risk_check_id": fill.risk_check_id,
        "quote_evidence_id": fill.quote_evidence_id,
        "created_at": (
            _stored_utc(fill.created_at).isoformat()
            if fill.created_at is not None
            else None
        ),
    }


def _cash_record(event: PaperCashEvent, order: PaperOrder | None) -> dict[str, Any]:
    return {
        "id": int(event.id),
        "seq": int(event.seq),
        "event_type": event.event_type,
        "amount": format(money(event.amount), "f"),
        "order_id": event.order_id,
        "source": order.source if order is not None else None,
        "execution_mode": order.execution_mode if order is not None else None,
        "created_at": (
            _stored_utc(event.created_at).isoformat()
            if event.created_at is not None
            else None
        ),
        "detail": event.detail_json,
    }


def _corporate_record(row: PaperCorporateEntitlement) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "business_key": row.business_key,
        "stock_code": row.stock_code,
        "action_type": row.action_type,
        "record_date": row.record_date.isoformat() if row.record_date else None,
        "ex_date": row.ex_date.isoformat() if row.ex_date else None,
        "pay_date": row.pay_date.isoformat() if row.pay_date else None,
        "listing_date": (
            row.listing_date.isoformat() if row.listing_date else None
        ),
        "cash_per_share": format(money(row.cash_per_share), "f"),
        "bonus_ratio": format(money(row.bonus_ratio), "f"),
        "eligible_quantity": int(row.eligible_quantity or 0),
        "receivable_cash": format(money(row.receivable_cash), "f"),
        "pending_shares": int(row.pending_shares or 0),
        "tax_rate": format(money(row.tax_rate), "f"),
        "implemented": bool(row.implemented),
        "status": row.status,
        "source_id": row.source_id,
        "vendor": row.vendor,
        "observed_at": (
            _stored_utc(row.observed_at).isoformat()
            if row.observed_at is not None
            else None
        ),
        "unresolved_reason": (
            (row.detail_json or {}).get("unresolved_reason")
            if isinstance(row.detail_json, dict)
            else None
        ),
    }


def _order_query(db: Session, filters: PaperRecordFilters):
    query = db.query(PaperOrder)
    if filters.stock_code:
        query = query.filter(PaperOrder.stock_code == filters.stock_code)
    if filters.source:
        query = query.filter(PaperOrder.source == filters.source)
    if filters.mode:
        query = query.filter(PaperOrder.execution_mode == filters.mode)
    if filters.status:
        query = query.filter(PaperOrder.status == filters.status)
    if filters.order_id:
        query = query.filter(PaperOrder.order_id == filters.order_id)
    if filters.date_from:
        query = query.filter(
            PaperOrder.created_at >= _date_start_utc(filters.date_from)
        )
    if filters.date_to:
        query = query.filter(
            PaperOrder.created_at < _date_end_utc(filters.date_to)
        )
    return query


def _records_for_kind(
    db: Session,
    kind: str,
    filters: PaperRecordFilters,
    after: list[Any] | None,
    limit: int,
):
    """Return ``(items, keys, has_more)`` for one resource page."""

    fetch = limit + 1
    if kind == "orders":
        query = _order_query(db, filters)
        if after is not None:
            query = query.filter(PaperOrder.id < int(after[0]))
        all_rows = query.order_by(PaperOrder.id.desc()).limit(fetch).all()
        has_more = len(all_rows) > limit
        rows = all_rows[:limit]
        authorization_ids = {
            order_id: authorization_id
            for order_id, authorization_id in db.query(
                PaperOrderAuthorization.order_id,
                PaperOrderAuthorization.id,
            ).filter(
                PaperOrderAuthorization.order_id.in_(
                    [row.order_id for row in rows] or [""]
                )
            )
        }
        items = [
            _order_view(db, row, authorization_ids.get(row.order_id))
            for row in rows
        ]
        keys = [[int(row.id)] for row in rows]
        return items, keys, has_more

    if kind == "fills":
        query = db.query(PaperFill, PaperOrder).join(
            PaperOrder, PaperOrder.order_id == PaperFill.order_id
        )
        if filters.stock_code:
            query = query.filter(PaperOrder.stock_code == filters.stock_code)
        if filters.source:
            query = query.filter(PaperOrder.source == filters.source)
        if filters.mode:
            query = query.filter(
                PaperOrder.execution_mode == filters.mode
            )
        if filters.status:
            query = query.filter(PaperOrder.status == filters.status)
        if filters.order_id:
            query = query.filter(PaperFill.order_id == filters.order_id)
        if filters.date_from:
            query = query.filter(
                PaperFill.trade_date >= filters.date_from.isoformat()
            )
        if filters.date_to:
            query = query.filter(
                PaperFill.trade_date <= filters.date_to.isoformat()
            )
        if after is not None:
            query = query.filter(PaperFill.id < int(after[0]))
        rows = (
            query.order_by(PaperFill.id.desc()).limit(fetch).all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [_fill_record(fill, order) for fill, order in rows]
        keys = [[int(fill.id)] for fill, _order in rows]
        return items, keys, has_more

    if kind == "cash-events":
        query = db.query(PaperCashEvent, PaperOrder).outerjoin(
            PaperOrder, PaperOrder.order_id == PaperCashEvent.order_id
        )
        if filters.source:
            query = query.filter(PaperOrder.source == filters.source)
        if filters.mode:
            query = query.filter(
                PaperOrder.execution_mode == filters.mode
            )
        if filters.status:
            query = query.filter(PaperOrder.status == filters.status)
        if filters.order_id:
            query = query.filter(PaperCashEvent.order_id == filters.order_id)
        if filters.date_from:
            query = query.filter(
                PaperCashEvent.created_at >= _date_start_utc(filters.date_from)
            )
        if filters.date_to:
            query = query.filter(
                PaperCashEvent.created_at < _date_end_utc(filters.date_to)
            )
        if after is not None:
            seq, row_id = int(after[0]), int(after[1])
            query = query.filter(
                or_(
                    PaperCashEvent.seq < seq,
                    and_(
                        PaperCashEvent.seq == seq,
                        PaperCashEvent.id < row_id,
                    ),
                )
            )
        rows = (
            query.order_by(
                PaperCashEvent.seq.desc(), PaperCashEvent.id.desc()
            )
            .limit(fetch)
            .all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [_cash_record(event, order) for event, order in rows]
        keys = [[int(event.seq), int(event.id)] for event, _order in rows]
        return items, keys, has_more

    if kind == "corporate-actions":
        query = db.query(PaperCorporateEntitlement)
        if filters.status:
            query = query.filter(
                PaperCorporateEntitlement.status == filters.status
            )
        if filters.date_from:
            query = query.filter(
                PaperCorporateEntitlement.record_date >= filters.date_from
            )
        if filters.date_to:
            query = query.filter(
                PaperCorporateEntitlement.record_date <= filters.date_to
            )
        if after is not None:
            query = query.filter(
                PaperCorporateEntitlement.id < int(after[0])
            )
        rows = (
            query.order_by(PaperCorporateEntitlement.id.desc())
            .limit(fetch)
            .all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [_corporate_record(row) for row in rows]
        keys = [[int(row.id)] for row in rows]
        return items, keys, has_more

    if kind == "equity":
        query = db.query(PaperEquitySnapshot)
        if filters.date_from:
            query = query.filter(
                PaperEquitySnapshot.observed_at
                >= _date_start_utc(filters.date_from)
            )
        if filters.date_to:
            query = query.filter(
                PaperEquitySnapshot.observed_at < _date_end_utc(filters.date_to)
            )
        if after is not None:
            try:
                observed = datetime.fromisoformat(str(after[0]))
                row_id = int(after[1])
            except (TypeError, ValueError) as exc:
                # A structurally valid cursor with an unusable ordering key is
                # still a cursor error, never a generic request validation one.
                raise PaperRecordCursorInvalid("invalid_cursor") from exc
            query = query.filter(
                or_(
                    PaperEquitySnapshot.observed_at < observed,
                    and_(
                        PaperEquitySnapshot.observed_at == observed,
                        PaperEquitySnapshot.id < row_id,
                    ),
                )
            )
        rows = (
            query.order_by(
                PaperEquitySnapshot.observed_at.desc(),
                PaperEquitySnapshot.id.desc(),
            )
            .limit(fetch)
            .all()
        )
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [_point_view(db, row) for row in rows]
        keys = [
            [row.observed_at.isoformat(), int(row.id)] for row in rows
        ]
        return items, keys, has_more

    raise ValueError(f"unsupported paper record kind: {kind!r}")


def list_paper_records(
    db: Session,
    kind: RecordKind,
    *,
    filters: PaperRecordFilters,
    cursor: str | None,
    limit: int,
) -> PaperRecordPage:
    """Stable, filter-bound cursor page for one append-only resource."""

    if kind not in _RESOURCE_KEYS:
        raise ValueError(f"unsupported paper record kind: {kind!r}")
    if not isinstance(filters, PaperRecordFilters):
        raise TypeError("filters must be PaperRecordFilters")
    if kind in ("equity", "corporate-actions") and (
        filters.source or filters.mode
    ):
        # Account-level resources carry no order identity: reject instead of
        # binding a filter the page cannot apply.
        raise PaperFilterInvalid(
            f"{kind} records do not support source/mode filters"
        )
    limit = _validate_limit(limit)
    fingerprint = _filter_fingerprint(filters)
    after = (
        _decode_cursor(cursor, kind=kind, fingerprint=fingerprint)
        if cursor
        else None
    )
    items, keys, has_more = _records_for_kind(
        db, kind, filters, after, limit
    )
    next_cursor = (
        _encode_cursor(kind, fingerprint, keys[-1])
        if has_more and keys
        else None
    )
    page_kind = _RESOURCE_KEYS[kind]
    payload: dict[str, Any] = {
        "kind": page_kind,
        # Echo the effective page size (the cursor fingerprint excludes limit).
        "filters": filters.model_copy(update={"limit": limit}),
        "next_cursor": next_cursor,
    }
    payload[_RESOURCE_KEYS[kind]] = items
    return PaperRecordPage(**payload)
