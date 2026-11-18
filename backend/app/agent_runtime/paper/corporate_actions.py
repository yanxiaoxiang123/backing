"""Auditable corporate-action evidence, entitlements and staged settlement.

Design sections 4 and 9.2/9.3.  This module is deliberately split in two:

* :func:`load_corporate_action_bundle` performs the only provider/network work.
  It must run outside the paper-account lock.  It reuses a successful same-day
  dividend *and* adjustment-factor sync instead of calling the provider again
  and turns the raw response rows into immutable :class:`CorporateActionTerms`.
  Missing coverage, conflicting terms and unsupported ex-dates are recorded as
  explicit unresolved reasons; an unavailable interface is never interpreted as
  "no corporate action".
* :func:`settle_corporate_actions` runs inside the caller's account lock and
  transaction and never touches the network.  It reconstructs record-date
  ownership from the complete fill/event ledger, writes the staged entitlement,
  ex-date receivable, cash settlement and share-listing facts with the unified
  account ``ledger_seq``, and keeps
  ``paper_corporate_entitlements.receivable_cash`` equal to the currently
  unreceived amount.

Cash only arrives through the ``dividend`` cash event referenced by the
``cash_settled`` stage, so replay can never count the receivable twice.  The
research tax assumption is fixed at 0% for this first version.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as daytime, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    CorporateActionTerms,
    CorporateSettlementResult,
)
from app.agent_runtime.paper.ledger import (
    DEFAULT_ACCOUNT_ID,
    average_cost,
    next_cash_event_seq,
    next_ledger_seq,
)
from app.agent_runtime.paper.money import ZERO, money
from app.domain.stock_codes import normalize_stock_code
from app.models.market_data import (
    CorporateActionObservation,
    MarketMetadataBatch,
    SecurityObservation,
)
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperFill,
    PaperOrder,
    PaperPosition,
)
from app.services.corporate_actions import metadata_snapshot
from app.services.market_data import as_date, digest, naive_utc

SHANGHAI = ZoneInfo("Asia/Shanghai")
#: A rolling settlement window.  When the account is not yet enabled the loader
#: audits from the first fill instead, so legacy gaps are still visible.
COVERAGE_LOOKBACK_DAYS = 400
EVIDENCE_KINDS = ("dividend", "adjustment_factor")
#: First-version research tax assumption; future models need a new event version.
TAX_RATE = ZERO
MARKET_CLOSE = daytime(15, 0)

_ACCOUNT = DEFAULT_ACCOUNT_ID

__all__ = [
    "COVERAGE_LOOKBACK_DAYS",
    "EVIDENCE_KINDS",
    "TAX_RATE",
    "corporate_action_blockers",
    "corporate_action_coverage_window",
    "load_corporate_action_bundle",
    "settle_corporate_actions",
    "sync_corporate_metadata",
]


# ---------------------------------------------------------------------------
# domain errors used to turn an evidence problem into a blocker, never a guess
# ---------------------------------------------------------------------------


class _OwnershipUnavailable(Exception):
    """The ledger cannot prove the record-date closing quantity."""


@dataclass
class _TermOutcome:
    processed: int = 0
    blockers: list[str] = field(default_factory=list)
    changed: bool = False


# ---------------------------------------------------------------------------
# time / account / coverage helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("corporate-action timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _shanghai_now(value: datetime) -> datetime:
    return _aware_utc(value).astimezone(SHANGHAI)


def _shanghai_date(value: datetime) -> date:
    return _shanghai_now(value).date()


def _shanghai_day_start_utc(day: date) -> datetime:
    return (
        datetime.combine(day, daytime.min, tzinfo=SHANGHAI)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _account_row(db: Session) -> PaperAccount | None:
    return (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == _ACCOUNT)
        .one_or_none()
    )


def _ledger_start_date(account: PaperAccount | None) -> date | None:
    if account is None or account.ledger_start_at is None:
        return None
    value = account.ledger_start_at
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(SHANGHAI).date()


def acknowledged_historical_keys(account: PaperAccount | None) -> frozenset[str]:
    """business_keys the user explicitly excluded before the ledger start.

    The exclusion is recorded in ``engine_status_json`` by mode enablement.  It
    must be read on every settlement round because the coverage window starts
    at ``ledger_start_at``: a term whose record date is older but whose ex-date
    is on/after the start is loaded again.  Only these exact keys are skipped;
    unacknowledged history still fails closed with the normal blocker.
    """

    if account is None or not isinstance(account.engine_status_json, dict):
        return frozenset()
    payload = account.engine_status_json.get("historical_company_actions_excluded")
    if not isinstance(payload, dict):
        return frozenset()
    keys = payload.get("keys")
    if not isinstance(keys, list):
        # Compatible with an acknowledgment written before ``keys`` existed.
        keys = [
            item.get("business_key")
            for item in payload.get("items") or []
            if isinstance(item, dict)
        ]
    return frozenset(str(key) for key in keys if key)


def _position(db: Session, stock_code: str) -> PaperPosition | None:
    return (
        db.query(PaperPosition)
        .filter(PaperPosition.stock_code == stock_code)
        .one_or_none()
    )


def _total_cost(position: PaperPosition) -> Decimal:
    total = money(position.total_cost) if position.total_cost is not None else ZERO
    listed = int(position.quantity or 0)
    if total == 0 and listed > 0 and position.avg_cost is not None:
        total = money(money(position.avg_cost) * listed)
    return total


def _has_current_holding(db: Session, stock_code: str) -> bool:
    position = _position(db, stock_code)
    if position is None:
        return False
    return int(position.quantity or 0) + int(position.pending_quantity or 0) > 0


def corporate_action_coverage_window(
    db: Session, stock_codes: set[str], *, now: datetime
) -> tuple[date, date]:
    """The date interval a settlement bundle must prove coverage for.

    After the accounting start this is the start date (bounded by the rolling
    lookback).  Before it is recorded, the audit starts at the first fill so
    legacy gaps remain visible; no money is written in that phase.
    """
    _aware_utc(now)
    codes = tuple(sorted({normalize_stock_code(code) for code in stock_codes}))
    end = _shanghai_date(now)
    floor = end - timedelta(days=COVERAGE_LOOKBACK_DAYS)
    account = _account_row(db)
    start = _ledger_start_date(account)
    if start is None:
        earliest = None
        if codes:
            earliest = (
                db.query(func.min(PaperFill.trade_date))
                .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
                .filter(PaperOrder.stock_code.in_(codes))
                .scalar()
            )
        if earliest:
            try:
                start = date.fromisoformat(str(earliest)[:10])
            except ValueError:
                start = floor
        else:
            start = floor
        # Audit older legacy history, but never go later than the rolling floor.
        if start > floor:
            start = floor
    else:
        start = max(start, floor)
    if codes:
        earlier_entitlement = (
            db.query(func.min(PaperCorporateEntitlement.record_date))
            .filter(
                PaperCorporateEntitlement.stock_code.in_(codes),
                PaperCorporateEntitlement.status.in_(("pending", "receivable")),
            )
            .scalar()
        )
        if earlier_entitlement is not None and earlier_entitlement < start:
            start = earlier_entitlement
    if start > end:
        start = end
    return start, end


def _batches_cover(batches: Iterable[MarketMetadataBatch], start: date, end: date) -> bool:
    merged = start
    for batch in sorted(batches, key=lambda row: (row.start_date, row.end_date)):
        if batch.start_date > merged:
            return False
        merged = max(merged, batch.end_date + timedelta(days=1))
        if merged > end:
            return True
    return merged > end


def _today_batches(
    db: Session, code: str, kind: str, start: date, end: date, now: datetime
) -> list[MarketMetadataBatch]:
    """Only a response observed on the current Shanghai day is execution evidence."""
    return (
        db.query(MarketMetadataBatch)
        .filter(
            MarketMetadataBatch.stock_code == code,
            MarketMetadataBatch.kind == kind,
            MarketMetadataBatch.observed_at >= _shanghai_day_start_utc(_shanghai_date(now)),
            MarketMetadataBatch.observed_at <= naive_utc(now),
            MarketMetadataBatch.start_date <= end,
            MarketMetadataBatch.end_date >= start,
        )
        .order_by(MarketMetadataBatch.observed_at, MarketMetadataBatch.batch_id)
        .all()
    )


def _same_day_coverage(
    db: Session, code: str, start: date, end: date, now: datetime
) -> tuple[bool, list[MarketMetadataBatch]]:
    batches: list[MarketMetadataBatch] = []
    for kind in EVIDENCE_KINDS:
        kind_batches = _today_batches(db, code, kind, start, end, now)
        if not _batches_cover(kind_batches, start, end):
            return False, batches
        batches.extend(kind_batches)
    return True, batches


def sync_corporate_metadata(db: Session, code: str, start: date, end: date) -> dict:
    """Provider entry point kept separate so tests can isolate the network.

    ``sync_metadata`` commits per step and reports derived announcement times
    for backtests.  Its return value is audited, never trusted: the bundle
    re-reads the persisted batches and their real ``observed_at`` timestamps.
    """
    from app.services.market_data_sync import sync_metadata

    return sync_metadata(db, code, start, end, rate_limit_s=0.0)


# ---------------------------------------------------------------------------
# raw-row evidence -> immutable terms
# ---------------------------------------------------------------------------


def _date_field(row: dict[str, Any], key: str) -> date | None:
    value = row.get(key)
    if value in (None, ""):
        return None
    return as_date(value)


def _decimal_field(row: dict[str, Any], key: str) -> Decimal:
    value = row.get(key)
    if value in (None, ""):
        return ZERO
    if isinstance(value, float):
        raise ValueError("corporate-action amounts must not be binary floats")
    return money(value)


def _implementation_announcement(row: dict[str, Any]) -> date | None:
    """The provider's implementation-announcement date, never a derived one.

    baostock returns both ``dividPlanAnnounceDate`` (the plan/proposal
    announcement) and ``dividPlanDate`` (the implementation announcement).
    Only the latter proves implemented terms; the former is audit context and
    must never make a row settle.  ``sync_metadata`` additionally derives
    ``announced_at = dividPlanDate + 1`` for backtests; that timestamp is not
    evidence either.
    """
    value = row.get("dividPlanDate")
    if value in (None, ""):
        return None
    return as_date(value)


def _announcement_datetime(value: date) -> datetime:
    return (
        datetime.combine(value, daytime.min, tzinfo=SHANGHAI)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _term_signature(value: CorporateActionTerms) -> tuple:
    return (
        value.stock_code,
        value.action_type,
        value.record_date,
        value.ex_date,
        value.pay_date,
        value.listing_date,
        money(value.cash_per_share),
        money(value.bonus_ratio),
        money(value.tax_rate),
    )


def _entitlement_signature(value: PaperCorporateEntitlement) -> tuple:
    return (
        value.stock_code,
        value.action_type,
        value.record_date,
        value.ex_date,
        value.pay_date,
        value.listing_date,
        money(value.cash_per_share),
        money(value.bonus_ratio),
        money(value.tax_rate),
    )


def _business_key(stock_code: str, record_date: date, ex_date: date, action_type: str) -> str:
    """Business identity only: source checksums/revisions must not create a new key."""
    return digest(
        {
            "stock_code": stock_code,
            "record_date": record_date.isoformat(),
            "ex_date": ex_date.isoformat(),
            "action_type": action_type,
        }
    )


def _provenance(
    db: Session, code: str, start: date, end: date, now: datetime
) -> dict[str, MarketMetadataBatch]:
    batches = (
        db.query(MarketMetadataBatch)
        .filter(
            MarketMetadataBatch.stock_code == code,
            MarketMetadataBatch.observed_at <= naive_utc(now),
            MarketMetadataBatch.start_date <= end,
            MarketMetadataBatch.end_date >= start,
        )
        .order_by(MarketMetadataBatch.observed_at, MarketMetadataBatch.batch_id)
        .all()
    )
    result: dict[str, MarketMetadataBatch] = {}
    for batch in batches:
        for row in batch.payload or []:
            result[digest(row)] = batch  # newest observation wins
    return result


def _build_terms(
    code: str,
    dividend_rows: list[dict],
    factor_rows: list[dict],
    provenance: dict[str, MarketMetadataBatch],
    *,
    start: date,
    end: date,
) -> tuple[list[CorporateActionTerms], list[str], set[date]]:
    reasons: list[str] = []
    supported: set[date] = set()
    built: dict[str, CorporateActionTerms] = {}
    conflicts: set[tuple[date, str]] = set()

    for row in dividend_rows:
        try:
            ex_date = _date_field(row, "dividOperateDate")
        except (TypeError, ValueError):
            reasons.append(f"corporate_action_unverified_terms:{code}:invalid_ex_date")
            continue
        if ex_date is None:
            continue
        record_date = None
        try:
            record_date = _date_field(row, "dividRegistDate")
        except (TypeError, ValueError):
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:invalid_record_date"
            )
            continue
        announcement = None
        try:
            announcement = _implementation_announcement(row)
        except (TypeError, ValueError):
            announcement = None
        if record_date is None or announcement is None:
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:"
                "implementation_announcement_missing"
            )
            continue
        if record_date >= ex_date:
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:invalid_record_date"
            )
            continue
        if announcement + timedelta(days=1) > ex_date:
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:"
                "late_implementation_announcement"
            )
            continue
        try:
            cash = _decimal_field(row, "dividCashPsBeforeTax")
            bonus = _decimal_field(row, "dividStocksPs") + _decimal_field(
                row, "dividReserveToStockPs"
            )
            pay_date = _date_field(row, "dividPayDate")
            listing_date = _date_field(row, "dividStockMarketDate")
        except (TypeError, ValueError):
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:invalid_amounts"
            )
            continue
        if cash < 0 or bonus < 0:
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:invalid_amounts"
            )
            continue
        if cash > 0 and (pay_date is None or pay_date < ex_date):
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:missing_payment_date"
            )
            continue
        if bonus > 0 and (listing_date is None or listing_date < ex_date):
            reasons.append(
                f"corporate_action_unverified_terms:{code}:{ex_date.isoformat()}:missing_listing_date"
            )
            continue
        supported.add(ex_date)
        batch = provenance.get(digest(row))
        if batch is None:
            reasons.append(
                f"corporate_action_evidence_conflict:{code}:{ex_date.isoformat()}:unbatched_row"
            )
            continue
        base = {
            "stock_code": code,
            "record_date": record_date,
            "ex_date": ex_date,
            "pay_date": pay_date,
            "listing_date": listing_date,
            "tax_rate": TAX_RATE,
            "implemented": True,
            "source_id": batch.batch_id,
            "vendor": batch.provider,
            "announced_at": _announcement_datetime(announcement),
            "observed_at": batch.observed_at,
            "checksum": digest(row),
        }
        for action_type, cash_per_share, bonus_ratio in (
            ("cash_dividend", cash, ZERO),
            ("bonus", ZERO, bonus),
        ):
            if cash_per_share == 0 and bonus_ratio == 0:
                continue
            key = _business_key(code, record_date, ex_date, action_type)
            term = CorporateActionTerms(
                business_key=key,
                action_type=action_type,
                cash_per_share=cash_per_share,
                bonus_ratio=bonus_ratio,
                **base,
            )
            previous = built.get(key)
            if previous is not None and _term_signature(previous) != _term_signature(term):
                conflicts.add((ex_date, action_type))
            built[key] = term

    for ex_date, action_type in sorted(conflicts):
        reasons.append(
            f"corporate_action_conflicting_terms:{code}:{ex_date.isoformat()}:{action_type}"
        )
    conflicting_keys = {
        key
        for key, term in built.items()
        if (term.ex_date, term.action_type) in conflicts
    }
    for key in conflicting_keys:
        built.pop(key, None)

    factor_ex_dates: set[date] = set()
    for row in factor_rows:
        try:
            value = _date_field(row, "dividOperateDate")
        except (TypeError, ValueError):
            continue
        if value is not None:
            factor_ex_dates.add(value)
    for ex_date in sorted(factor_ex_dates - supported):
        if start <= ex_date <= end:
            reasons.append(
                f"corporate_action_unsupported:{code}:{ex_date.isoformat()}"
            )

    ordered = sorted(
        built.values(),
        key=lambda term: (term.ex_date, term.record_date, term.action_type),
    )
    return ordered, reasons, supported


def _delisting_conflicts(db: Session, code: str, *, now: datetime) -> list[str]:
    """A delisted (or delisting-arrangement) security needs manual settlement."""
    today = _shanghai_date(now)
    observation = (
        db.query(SecurityObservation)
        .filter(
            SecurityObservation.stock_code == code,
            SecurityObservation.observed_at <= naive_utc(now),
            SecurityObservation.effective_date <= today,
        )
        .order_by(
            SecurityObservation.observed_at.desc(), SecurityObservation.id.desc()
        )
        .first()
    )
    if observation is None:
        return []
    if observation.status in {"delisted", "delisting_arrangement"} or (
        observation.delisted_on is not None and observation.delisted_on <= today
    ):
        return [f"corporate_action_unsupported:{code}:delisting"]
    return []


def _observation_conflicts(
    db: Session, code: str, supported: set[date], *, start: date, end: date, now: datetime
) -> list[str]:
    """Observations whose ex-date has no implemented raw row are a conflict.

    This is what makes a derived announcement timestamp (or a plan-only record)
    insufficient: the observation exists, but today's proven dividend response
    has no matching implemented terms.
    """
    observations = (
        db.query(CorporateActionObservation)
        .filter(
            CorporateActionObservation.stock_code == code,
            CorporateActionObservation.kind == "dividend",
            CorporateActionObservation.effective_date >= start,
            CorporateActionObservation.effective_date <= end,
            CorporateActionObservation.announced_at.is_not(None),
            CorporateActionObservation.observed_at <= naive_utc(now),
        )
        .order_by(CorporateActionObservation.effective_date)
        .all()
    )
    reasons = []
    for observation in observations:
        if observation.effective_date not in supported:
            reasons.append(
                f"corporate_action_evidence_conflict:{code}:"
                f"{observation.effective_date.isoformat()}"
            )
    return reasons


# ---------------------------------------------------------------------------
# bundle loader (network happens here, never under the ledger lock)
# ---------------------------------------------------------------------------


def load_corporate_action_bundle(
    db: Session, stock_codes: set[str], *, now: datetime
) -> CorporateActionBundle:
    """Build the execution evidence bundle for ``stock_codes``.

    A same-day successful dividend and adjustment-factor response is reused.
    Otherwise ``sync_metadata`` runs once per security (and its internal
    commits/lock are its own); the persisted batches are then audited again.
    Provider failure or incomplete coverage becomes ``missing`` and an explicit
    unresolved reason, never "verified empty".
    """
    _aware_utc(now)
    codes = tuple(sorted({normalize_stock_code(code) for code in stock_codes}))
    if not codes:
        return CorporateActionBundle()

    start, end = corporate_action_coverage_window(db, set(codes), now=now)
    covered: set[str] = set()
    missing: set[str] = set()
    verified_empty: set[str] = set()
    terms: list[CorporateActionTerms] = []
    reasons: list[str] = []
    observed_batches: list[datetime] = []

    for code in codes:
        evidence_now = now
        complete, batches = _same_day_coverage(db, code, start, end, evidence_now)
        if not complete:
            try:
                sync_corporate_metadata(db, code, start, end)
            except Exception:
                reasons.append(f"corporate_action_sync_failed:{code}")
            # The sync observes after the decision timestamp supplied to this
            # call; accept the evidence it just completed without waiting for a
            # later cycle (batch timestamps remain the provider-written truth).
            evidence_now = max(now, datetime.now(timezone.utc))
            complete, batches = _same_day_coverage(db, code, start, end, evidence_now)
        if not complete:
            missing.add(code)
            continue
        covered.add(code)
        observed_batches.extend(batch.observed_at for batch in batches if batch.observed_at)

        try:
            dividend_rows, _ = metadata_snapshot(
                db, code, "dividend", start, end, observed_before=evidence_now
            )
            factor_rows, _ = metadata_snapshot(
                db, code, "adjustment_factor", start, end, observed_before=evidence_now
            )
        except ValueError:
            # Today's batches are complete, but the historical merge is not.
            covered.discard(code)
            missing.add(code)
            reasons.append(f"corporate_action_coverage_missing:{code}")
            continue

        provenance = _provenance(db, code, start, end, evidence_now)
        code_terms, code_reasons, supported = _build_terms(
            code, dividend_rows, factor_rows, provenance, start=start, end=end
        )
        code_reasons.extend(
            _observation_conflicts(
                db, code, supported, start=start, end=end, now=evidence_now
            )
        )
        code_reasons.extend(_delisting_conflicts(db, code, now=evidence_now))
        terms.extend(code_terms)
        reasons.extend(code_reasons)
        if not dividend_rows and not factor_rows and not code_reasons:
            verified_empty.add(code)

    return CorporateActionBundle(
        terms=tuple(terms),
        verified_empty=frozenset(verified_empty),
        missing=frozenset(missing),
        covered=frozenset(covered),
        synced_at=max(observed_batches) if observed_batches else None,
        unresolved_reasons=tuple(_dedup(reasons)),
    )


# ---------------------------------------------------------------------------
# record-date ownership reconstruction
# ---------------------------------------------------------------------------


def _closing_listed_quantity(
    db: Session, stock_code: str, record_date: date
) -> int:
    """Rebuild record-date closing listed shares from the event ledger.

    Current position quantities are never used: a buy on the ex-date, or a sale
    after the record date, must not change the entitlement.  A position without
    fill history cannot be reconstructed and fails closed.
    """
    db.flush()
    fills = (
        db.query(PaperFill, PaperOrder)
        .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
        .filter(
            PaperOrder.stock_code == stock_code,
            PaperFill.trade_date <= record_date.isoformat(),
        )
        .all()
    )
    listed_events = (
        db.query(PaperCorporateActionEvent)
        .join(
            PaperCorporateEntitlement,
            PaperCorporateEntitlement.business_key
            == PaperCorporateActionEvent.business_key,
        )
        .filter(
            PaperCorporateEntitlement.stock_code == stock_code,
            PaperCorporateActionEvent.stage == "shares_listed",
            PaperCorporateActionEvent.effective_date <= record_date,
        )
        .all()
    )
    if not fills and not listed_events:
        # No history at or before the record date.  A security whose complete
        # ledger history starts later (e.g. first bought on the ex-date) simply
        # had no ownership then; only a position with no ledger history at all
        # is an irreconcilable history gap.
        has_any_fill = (
            db.query(PaperFill.id)
            .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
            .filter(PaperOrder.stock_code == stock_code)
            .first()
            is not None
        )
        has_any_listing = (
            db.query(PaperCorporateActionEvent.id)
            .join(
                PaperCorporateEntitlement,
                PaperCorporateEntitlement.business_key
                == PaperCorporateActionEvent.business_key,
            )
            .filter(
                PaperCorporateEntitlement.stock_code == stock_code,
                PaperCorporateActionEvent.stage == "shares_listed",
            )
            .first()
            is not None
        )
        if not has_any_fill and not has_any_listing:
            position = _position(db, stock_code)
            if position is not None and _has_current_holding(db, stock_code):
                raise _OwnershipUnavailable("ledger_history_missing")
        return 0

    operations: list[tuple[date, int, int, Any]] = []
    for event in listed_events:
        operations.append(
            (event.effective_date, int(event.ledger_seq), 0, int(event.shares_delta or 0))
        )
    for fill, order in fills:
        try:
            trade_date = date.fromisoformat(str(fill.trade_date)[:10])
        except (TypeError, ValueError) as exc:
            raise _OwnershipUnavailable("invalid_trade_date") from exc
        sequence = (
            int(fill.ledger_seq)
            if fill.ledger_seq is not None
            else 10**9 + int(fill.id)
        )
        operations.append(
            (trade_date, sequence, 1, (order.side, int(fill.quantity or 0)))
        )
    operations.sort(key=lambda item: (item[0], item[1], item[2]))

    listed = 0
    for _day, _sequence, kind, payload in operations:
        if kind == 0:
            listed += int(payload)
            continue
        side, quantity = payload
        if side == "buy":
            listed += quantity
        elif side == "sell":
            if quantity > listed:
                raise _OwnershipUnavailable("sell_before_available_holding")
            listed -= quantity
        else:
            raise _OwnershipUnavailable("unsupported_side")
    return listed


def _record_close_known(record_date: date, now: datetime) -> bool:
    local = _shanghai_now(now)
    if record_date < local.date():
        return True
    if record_date > local.date():
        return False
    return local.time() >= MARKET_CLOSE


# ---------------------------------------------------------------------------
# entitlement persistence
# ---------------------------------------------------------------------------


def _find_entitlement(db: Session, business_key: str) -> PaperCorporateEntitlement | None:
    return (
        db.query(PaperCorporateEntitlement)
        .filter(PaperCorporateEntitlement.business_key == business_key)
        .one_or_none()
    )


def _source_revision(term: CorporateActionTerms, now: datetime) -> dict[str, Any]:
    return {
        "checksum": term.checksum,
        "source_id": term.source_id,
        "vendor": term.vendor,
        "observed_at": term.observed_at.isoformat() if term.observed_at else None,
        "announced_at": term.announced_at.isoformat() if term.announced_at else None,
        "checked_at": naive_utc(now).isoformat(),
    }


def _create_entitlement(
    db: Session, term: CorporateActionTerms, *, now: datetime
) -> PaperCorporateEntitlement:
    row = PaperCorporateEntitlement(
        business_key=term.business_key,
        stock_code=term.stock_code,
        action_type=term.action_type,
        record_date=term.record_date,
        ex_date=term.ex_date,
        pay_date=term.pay_date,
        listing_date=term.listing_date,
        cash_per_share=money(term.cash_per_share),
        bonus_ratio=money(term.bonus_ratio),
        eligible_quantity=0,
        receivable_cash=ZERO,
        pending_shares=0,
        tax_rate=money(term.tax_rate),
        implemented=bool(term.implemented),
        status="pending",
        source_id=term.source_id,
        vendor=term.vendor,
        announced_at=naive_utc(term.announced_at) if term.announced_at else None,
        observed_at=naive_utc(term.observed_at) if term.observed_at else None,
        terms_checksum=term.checksum,
        detail_json={
            "source_revisions": [_source_revision(term, now)],
            "booked_at": naive_utc(now).isoformat(),
        },
    )
    db.add(row)
    db.flush()
    return row


def _record_source_revision(
    db: Session, entitlement: PaperCorporateEntitlement, term: CorporateActionTerms, *, now: datetime
) -> bool:
    detail = dict(entitlement.detail_json or {})
    revisions = list(detail.get("source_revisions") or [])
    entry = _source_revision(term, now)
    # A daily unchanged response is the same evidence, not a new revision; only
    # an actual content (checksum) change belongs in the audit trail.
    if entry["checksum"] in {revision.get("checksum") for revision in revisions}:
        return False
    revisions.append(entry)
    detail["source_revisions"] = revisions
    detail["last_source_revision_at"] = naive_utc(now).isoformat()
    entitlement.detail_json = detail
    db.flush()
    return True


def _mark_unresolved(
    db: Session, entitlement: PaperCorporateEntitlement, reason: str, *, now: datetime
) -> str:
    entitlement.status = "unresolved"
    detail = dict(entitlement.detail_json or {})
    detail["unresolved_reason"] = reason
    detail["unresolved_at"] = naive_utc(now).isoformat()
    entitlement.detail_json = detail
    db.flush()
    return f"corporate_action_unresolved:{entitlement.business_key}:{reason}"


def _unresolved_blocker(entitlement: PaperCorporateEntitlement) -> str:
    reason = (entitlement.detail_json or {}).get("unresolved_reason")
    return (
        f"corporate_action_unresolved:{entitlement.business_key}"
        + (f":{reason}" if reason else "")
    )


def _stage_event(
    db: Session, business_key: str, stage: str
) -> PaperCorporateActionEvent | None:
    return (
        db.query(PaperCorporateActionEvent)
        .filter(
            PaperCorporateActionEvent.business_key == business_key,
            PaperCorporateActionEvent.stage == stage,
        )
        .one_or_none()
    )


def _write_event(
    db: Session,
    business_key: str,
    stage: str,
    *,
    effective_date: date,
    now: datetime,
    cash_amount: Decimal = ZERO,
    shares_delta: int = 0,
    cash_event_id: int | None = None,
    detail: dict[str, Any] | None = None,
) -> PaperCorporateActionEvent:
    sequence = next_ledger_seq(db)
    payload = {
        "effective_date": effective_date.isoformat(),
        "recorded_at": naive_utc(now).isoformat(),
    }
    payload.update(detail or {})
    event = PaperCorporateActionEvent(
        account_id=_ACCOUNT,
        business_key=business_key,
        stage=stage,
        ledger_seq=sequence,
        effective_date=effective_date,
        recorded_at=naive_utc(now),
        cash_amount=money(cash_amount),
        shares_delta=int(shares_delta),
        cash_event_id=cash_event_id,
        detail_json=payload,
    )
    db.add(event)
    db.flush()
    return event


def _write_dividend_cash(
    db: Session,
    account: PaperAccount,
    entitlement: PaperCorporateEntitlement,
    term: CorporateActionTerms,
    *,
    amount: Decimal,
    now: datetime,
) -> PaperCashEvent:
    """The linked dividend cash event: the only place settlement adds cash."""
    sequence = next_cash_event_seq(db)
    event = PaperCashEvent(
        seq=sequence,
        event_type="dividend",
        amount=money(amount),
        detail_json={
            "business_key": entitlement.business_key,
            "stock_code": entitlement.stock_code,
            "action_type": entitlement.action_type,
            "pay_date": term.pay_date.isoformat() if term.pay_date else None,
            "record_date": term.record_date.isoformat(),
            "tax_rate": format(money(entitlement.tax_rate), "f"),
            "terms_checksum": entitlement.terms_checksum,
            "source_id": entitlement.source_id,
            "recorded_at": naive_utc(now).isoformat(),
        },
    )
    db.add(event)
    db.flush()
    return event


def _apply_pending_shares(db: Session, stock_code: str, shares: int) -> None:
    position = _position(db, stock_code)
    if position is None:
        position = PaperPosition(
            stock_code=stock_code,
            quantity=0,
            pending_quantity=0,
            avg_cost=ZERO,
            total_cost=ZERO,
        )
        db.add(position)
        db.flush()
    total = _total_cost(position)
    position.pending_quantity = int(position.pending_quantity or 0) + int(shares)
    position.total_cost = total
    position.avg_cost = average_cost(
        total, int(position.quantity or 0), int(position.pending_quantity or 0)
    )
    db.flush()


def _apply_listed_shares(db: Session, stock_code: str, shares: int) -> None:
    position = _position(db, stock_code)
    if position is None:
        position = PaperPosition(
            stock_code=stock_code,
            quantity=0,
            pending_quantity=0,
            avg_cost=ZERO,
            total_cost=ZERO,
        )
        db.add(position)
        db.flush()
    total = _total_cost(position)
    position.pending_quantity = max(
        0, int(position.pending_quantity or 0) - int(shares)
    )
    position.quantity = int(position.quantity or 0) + int(shares)
    position.total_cost = total
    position.avg_cost = average_cost(
        total, int(position.quantity or 0), int(position.pending_quantity or 0)
    )
    db.flush()


def _status(entitlement: PaperCorporateEntitlement) -> str:
    if money(entitlement.receivable_cash) <= 0 and int(
        entitlement.pending_shares or 0
    ) <= 0:
        return "settled"
    return "receivable"


def _term_problem(term: CorporateActionTerms) -> str | None:
    if not term.implemented:
        return "terms_not_implemented"
    if term.record_date >= term.ex_date:
        return "invalid_record_date"
    cash = money(term.cash_per_share)
    bonus = money(term.bonus_ratio)
    if cash < 0 or bonus < 0:
        return "invalid_amounts"
    if cash == 0 and bonus == 0:
        return "empty_distribution"
    if cash > 0 and (term.pay_date is None or term.pay_date < term.ex_date):
        return "missing_payment_date"
    if bonus > 0 and (term.listing_date is None or term.listing_date < term.ex_date):
        return "missing_listing_date"
    if money(term.tax_rate) != ZERO:
        return "unsupported_tax_assumption"
    return None


# ---------------------------------------------------------------------------
# staged settlement (caller owns the lock and transaction)
# ---------------------------------------------------------------------------


def _settle_term(
    db: Session,
    account: PaperAccount,
    term: CorporateActionTerms,
    *,
    now: datetime,
    ledger_start: date,
    acknowledged_keys: frozenset[str] = frozenset(),
) -> _TermOutcome:
    if term.business_key in acknowledged_keys and term.record_date < ledger_start:
        # Explicitly acknowledged legacy history: never book an entitlement and
        # never create an unresolved blocker for it.
        return _TermOutcome()
    existing = _find_entitlement(db, term.business_key)
    if existing is not None and existing.status == "unresolved":
        return _TermOutcome(
            0, [_unresolved_blocker(existing)], False
        )

    problem = _term_problem(term)
    if problem is not None:
        if existing is not None:
            blocker = _mark_unresolved(db, existing, problem, now=now)
            return _TermOutcome(0, [blocker], True)
        return _TermOutcome(
            0, [f"corporate_action_unresolved:{term.business_key}:{problem}"], False
        )

    if existing is not None:
        if _entitlement_signature(existing) != _term_signature(term):
            blocker = _mark_unresolved(
                db, existing, "terms_corrected_after_booking", now=now
            )
            return _TermOutcome(0, [blocker], True)
        _record_source_revision(db, existing, term, now=now)
        if not existing.implemented and term.implemented:
            existing.implemented = True
            db.flush()

    entitlement_stage = (
        _stage_event(db, term.business_key, "entitlement")
        if existing is not None
        else None
    )
    if entitlement_stage is not None:
        eligible: int | None = int(existing.eligible_quantity or 0)
        close_known = True
    else:
        close_known = _record_close_known(term.record_date, now)
        eligible = None
        if close_known:
            try:
                eligible = _closing_listed_quantity(db, term.stock_code, term.record_date)
            except _OwnershipUnavailable as exc:
                entitlement = existing or _create_entitlement(db, term, now=now)
                blocker = _mark_unresolved(
                    db, entitlement, f"ownership_history_unavailable:{exc}", now=now
                )
                return _TermOutcome(0, [blocker], True)

    if term.record_date < ledger_start:
        # The entitlement was decided under legacy accounting.  Never invent
        # historical money/shares; require explicit reconciliation first.
        if existing is None and (eligible or 0) <= 0:
            return _TermOutcome()
        entitlement = existing or _create_entitlement(db, term, now=now)
        blocker = _mark_unresolved(
            db, entitlement, "record_date_before_ledger_start", now=now
        )
        return _TermOutcome(0, [blocker], True)

    if existing is None and close_known and (eligible or 0) <= 0:
        # Proven zero ownership: no row to audit and nothing to settle.
        return _TermOutcome()
    if existing is None and not close_known and not _has_current_holding(
        db, term.stock_code
    ):
        # A future record date only matters for a security the account holds.
        return _TermOutcome()

    entitlement = existing or _create_entitlement(db, term, now=now)
    processed = 0
    changed = False

    if entitlement_stage is None and close_known:
        _write_event(
            db,
            term.business_key,
            "entitlement",
            effective_date=term.record_date,
            now=now,
            detail={
                "eligible_quantity": eligible,
                "method": "ledger_replay",
                "terms_checksum": entitlement.terms_checksum,
                "source_id": entitlement.source_id,
            },
        )
        entitlement.eligible_quantity = int(eligible or 0)
        db.flush()
        processed += 1
        changed = True

    today = _shanghai_date(now)
    if today < term.ex_date:
        if changed:
            entitlement.status = _status(entitlement)
        db.flush()
        return _TermOutcome(processed, [], changed)

    if _stage_event(db, term.business_key, "entitlement") is None:
        blocker = _mark_unresolved(
            db, entitlement, "record_date_ownership_unknown", now=now
        )
        return _TermOutcome(processed, [blocker], True)

    ex_event = _stage_event(db, term.business_key, "ex_date_receivable")
    if ex_event is None:
        if term.action_type == "cash_dividend":
            cash_amount = money(
                Decimal(int(entitlement.eligible_quantity or 0))
                * money(term.cash_per_share)
                * (Decimal(1) - money(term.tax_rate))
            )
            shares_delta = 0
        else:
            raw_shares = Decimal(int(entitlement.eligible_quantity or 0)) * money(
                term.bonus_ratio
            )
            if raw_shares != raw_shares.to_integral_value():
                blocker = _mark_unresolved(
                    db, entitlement, "fractional_bonus_allocation", now=now
                )
                return _TermOutcome(processed, [blocker], True)
            cash_amount = ZERO
            shares_delta = int(raw_shares)
        ex_event = _write_event(
            db,
            term.business_key,
            "ex_date_receivable",
            effective_date=term.ex_date,
            now=now,
            cash_amount=cash_amount,
            shares_delta=shares_delta,
            detail={
                "eligible_quantity": int(entitlement.eligible_quantity or 0),
                "cash_per_share": format(money(term.cash_per_share), "f"),
                "bonus_ratio": format(money(term.bonus_ratio), "f"),
                "tax_rate": format(money(term.tax_rate), "f"),
            },
        )
        entitlement.receivable_cash = money(
            money(entitlement.receivable_cash) + cash_amount
        )
        entitlement.pending_shares = int(entitlement.pending_shares or 0) + int(
            shares_delta
        )
        if shares_delta:
            _apply_pending_shares(db, term.stock_code, shares_delta)
        db.flush()
        processed += 1
        changed = True

    if term.action_type == "cash_dividend":
        amount = money(ex_event.cash_amount)
        if (
            amount > 0
            and term.pay_date is not None
            and today >= term.pay_date
            and _stage_event(db, term.business_key, "cash_settled") is None
        ):
            if money(entitlement.receivable_cash) < amount:
                blocker = _mark_unresolved(
                    db, entitlement, "receivable_mismatch", now=now
                )
                return _TermOutcome(processed, [blocker], True)
            cash_event = _write_dividend_cash(
                db,
                account,
                entitlement,
                term,
                amount=amount,
                now=now,
            )
            _write_event(
                db,
                term.business_key,
                "cash_settled",
                effective_date=term.pay_date,
                now=now,
                cash_amount=amount,
                cash_event_id=cash_event.id,
                detail={
                    "cash_event_seq": int(cash_event.seq),
                    "terms_checksum": entitlement.terms_checksum,
                    "source_id": entitlement.source_id,
                },
            )
            entitlement.receivable_cash = money(
                money(entitlement.receivable_cash) - amount
            )
            account.cash = money(money(account.cash) + amount)
            db.flush()
            processed += 1
            changed = True

    if term.action_type == "bonus":
        shares_delta = int(ex_event.shares_delta or 0)
        if (
            shares_delta > 0
            and term.listing_date is not None
            and today >= term.listing_date
            and _stage_event(db, term.business_key, "shares_listed") is None
        ):
            if int(entitlement.pending_shares or 0) < shares_delta:
                blocker = _mark_unresolved(
                    db, entitlement, "pending_share_mismatch", now=now
                )
                return _TermOutcome(processed, [blocker], True)
            _write_event(
                db,
                term.business_key,
                "shares_listed",
                effective_date=term.listing_date,
                now=now,
                shares_delta=shares_delta,
                detail={
                    "eligible_quantity": int(entitlement.eligible_quantity or 0),
                    "terms_checksum": entitlement.terms_checksum,
                    "source_id": entitlement.source_id,
                },
            )
            entitlement.pending_shares = int(entitlement.pending_shares or 0) - int(
                shares_delta
            )
            _apply_listed_shares(db, term.stock_code, shares_delta)
            db.flush()
            processed += 1
            changed = True

    if changed:
        entitlement.status = _status(entitlement)
    db.flush()
    return _TermOutcome(processed, [], changed)


def _entitlement_blockers(db: Session) -> list[str]:
    blockers: list[str] = []
    for entitlement in db.query(PaperCorporateEntitlement).order_by(
        PaperCorporateEntitlement.id
    ):
        if entitlement.status == "unresolved":
            blockers.append(_unresolved_blocker(entitlement))
        if not entitlement.implemented:
            blockers.append(
                f"corporate_action_not_implemented:{entitlement.business_key}"
            )
    return blockers


def _persist_blockers(
    db: Session, account: PaperAccount, blockers: list[str], *, now: datetime
) -> bool:
    status = dict(account.engine_status_json or {})
    stored = list(status.get("corporate_action_blockers") or [])
    current = sorted(set(blockers))
    if current == stored:
        return False
    if not current and "corporate_action_blockers" not in status:
        return False
    status["corporate_action_blockers"] = current
    status["corporate_action_blockers_at"] = naive_utc(now).isoformat()
    account.engine_status_json = status
    db.flush()
    return True


def corporate_action_blockers(db: Session) -> list[str]:
    """Persisted blockers for activation/mode-switch checks.

    Bundle coverage gaps are returned by the current bundle.  This function
    reports facts that outlive one cycle: unresolved entitlements, terms without
    implementation evidence, the last persisted coverage/conflict set, and
    outstanding receivables/pending shares.  The latter two only prevent
    switching back to ``daily_open`` (a mode that cannot represent them); they
    are not trading blockers while the intraday engine keeps settling them.
    """
    blockers: list[str] = []
    account = _account_row(db)
    if account is not None and isinstance(account.engine_status_json, dict):
        stored = account.engine_status_json.get("corporate_action_blockers") or []
        blockers.extend(str(value) for value in stored)
    blockers.extend(_entitlement_blockers(db))
    for entitlement in db.query(PaperCorporateEntitlement).order_by(
        PaperCorporateEntitlement.id
    ):
        if money(entitlement.receivable_cash) > 0:
            blockers.append(
                f"corporate_action_receivable_unsettled:{entitlement.business_key}"
            )
        if int(entitlement.pending_shares or 0) > 0:
            blockers.append(
                f"corporate_action_shares_pending:{entitlement.business_key}"
            )
    return sorted(set(blockers))


def _dedup(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


@dataclass
class _Reconciliation:
    blockers: list[str] = field(default_factory=list)
    changed: bool = False


def _reconcile_existing_entitlements(
    db: Session, bundle: CorporateActionBundle, *, now: datetime
) -> _Reconciliation:
    """Compare already-booked entitlements with the current verified terms.

    A corrected record/ex/pay/listing date changes the business key.  Without
    this comparison the old entitlement would keep its receivable/payment while
    the new key books a second one.  Any disappeared/replaced key, changed
    economic signature, invalid term or already-unresolved entitlement inside
    the coverage window stops the whole round: no new term is booked and no
    cash/share adjustment is made until reconciliation.
    """
    covered = sorted(set(bundle.covered) | set(bundle.verified_empty))
    result = _Reconciliation()
    if not covered:
        return result
    start, end = corporate_action_coverage_window(db, set(covered), now=now)
    current_by_key = {term.business_key: term for term in bundle.terms}

    for term in bundle.terms:
        problem = _term_problem(term)
        if problem is not None:
            result.blockers.append(
                f"corporate_action_unresolved:{term.business_key}:{problem}"
            )
            result.changed = True

    existing = (
        db.query(PaperCorporateEntitlement)
        .filter(
            PaperCorporateEntitlement.stock_code.in_(covered),
            PaperCorporateEntitlement.record_date <= end,
            PaperCorporateEntitlement.ex_date >= start,
            PaperCorporateEntitlement.ex_date <= end,
        )
        .order_by(PaperCorporateEntitlement.id)
        .all()
    )
    for entitlement in existing:
        if entitlement.status == "unresolved":
            result.blockers.append(_unresolved_blocker(entitlement))
            continue
        term = current_by_key.get(entitlement.business_key)
        if term is not None:
            if _entitlement_signature(entitlement) != _term_signature(term):
                result.blockers.append(
                    _mark_unresolved(
                        db, entitlement, "terms_corrected_after_booking", now=now
                    )
                )
                result.changed = True
            continue
        # The business-key identity (security + record/ex/date + type) vanished.
        # Treat it as a source revision that changed dates or removed the action;
        # never settle a replacement term in the same round.
        result.blockers.append(
            _mark_unresolved(
                db, entitlement, "terms_revised_or_missing", now=now
            )
        )
        result.changed = True
    return result


def settle_corporate_actions(
    db: Session, bundle: CorporateActionBundle, *, now: datetime
) -> CorporateSettlementResult:
    """Settle every due phase atomically inside the caller's transaction.

    Never commits, never fetches the network and never guesses an amount.  A
    domain problem becomes an explicit blocker and an ``unresolved``
    entitlement; unexpected database/programming failures propagate so the
    caller can roll the whole unit of work back.
    """
    now_utc = _aware_utc(now)
    account = _account_row(db)
    if account is None:
        return CorporateSettlementResult(blockers=["paper_account_missing"])

    blockers: list[str] = list(bundle.unresolved_reasons)
    blockers.extend(
        f"corporate_action_coverage_missing:{code}"
        for code in sorted(bundle.missing)
    )
    ledger_start = _ledger_start_date(account)
    if ledger_start is None:
        # The engine start must be written before any entitlement is settled;
        # otherwise enabling would silently backfill legacy money.
        return CorporateSettlementResult(
            processed=0,
            blockers=_dedup(blockers + ["corporate_action_ledger_start_missing"]),
        )

    # The coverage window starts at ledger_start_at, so a term whose record
    # date is older but whose ex-date is on/after the start is loaded again on
    # later cycles.  Remove only the explicitly acknowledged keys; any other
    # pre-start term still fails closed in ``_settle_term``.
    acknowledged = acknowledged_historical_keys(account)
    if acknowledged:
        bundle = replace(
            bundle,
            terms=tuple(
                term
                for term in bundle.terms
                if not (
                    term.business_key in acknowledged
                    and term.record_date < ledger_start
                )
            ),
        )

    # A conflict anywhere in the evidence or in the already-booked terms stops
    # the whole round.  In particular a date revision must not book a second
    # entitlement/payment while the old receivable or cash remains.
    reconciliation = _reconcile_existing_entitlements(db, bundle, now=now_utc)
    blockers.extend(reconciliation.blockers)
    if blockers or reconciliation.changed:
        blockers.extend(_entitlement_blockers(db))
        blockers = _dedup(blockers)
        persisted_change = _persist_blockers(db, account, blockers, now=now_utc)
        if reconciliation.changed or persisted_change:
            account.revision = int(account.revision or 0) + 1
            db.flush()
        return CorporateSettlementResult(processed=0, blockers=sorted(blockers))

    processed = 0
    changed = False
    for term in sorted(
        bundle.terms,
        key=lambda item: (
            item.ex_date,
            item.record_date,
            item.stock_code,
            item.action_type,
        ),
    ):
        outcome = _settle_term(
            db,
            account,
            term,
            now=now_utc,
            ledger_start=ledger_start,
            acknowledged_keys=acknowledged,
        )
        processed += outcome.processed
        blockers.extend(outcome.blockers)
        changed = changed or outcome.changed

    blockers.extend(_entitlement_blockers(db))
    blockers = _dedup(blockers)
    persisted_change = _persist_blockers(db, account, blockers, now=now_utc)
    if processed or changed or persisted_change:
        account.revision = int(account.revision or 0) + 1
        db.flush()

    return CorporateSettlementResult(
        processed=processed, blockers=sorted(blockers)
    )
