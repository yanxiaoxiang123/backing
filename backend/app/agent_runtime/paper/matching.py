"""Causal snapshot matching for intraday paper orders (Task 7).

The caller collects market/company-action evidence *outside* the ledger lock
and passes immutable :class:`ExecutionFacts` plus one
:class:`QuoteQualification` per security.  This module then

1. takes the cross-process paper mutation lock and one transaction;
2. re-reads the account revision/state/pause flag and the judgement time;
3. settles corporate actions that are already due;
4. walks every ``open`` intraday order in ``activated_at``/``id`` order,
   re-reading the account and risk settings before each order;
5. for the first causal, in-session snapshot that reaches the limit, writes the
   pre-fill risk/quote evidence and settles the whole order atomically.

Fills, freezes, cash, positions, authorizations and events share one
transaction.  An ineligible snapshot only makes the order wait; a complete
snapshot that violates a hard financial/position/risk rule cancels the order
with ``risk_blocked:<reason>``, releases the freeze and records engine-level
evidence so the order cannot stay frozen without an explanation.

A stale ``ExecutionFacts.account_revision`` (the account changed after the
evidence was collected) skips the round instead of trading on outdated account
state.  Nothing here performs network I/O or commits before the caller's single
transaction boundary.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Mapping, TypeVar

from sqlalchemy.orm import Session

from app.agent_runtime.paper import ledger as paper_ledger
from app.agent_runtime.paper.contracts import (
    AccountFacts,
    ExecutionFacts,
    OrderIntent,
    QuoteQualification,
    economic_fingerprint,
)
from app.agent_runtime.paper.corporate_actions import settle_corporate_actions
from app.agent_runtime.paper.errors import (
    PaperLedgerBusy,
    PaperModeConflict,
    PaperOrderNotExecutable,
)
from app.agent_runtime.paper.intraday_rules import match_snapshot
from app.agent_runtime.paper.ledger import read_account_facts, release_reservation
from app.agent_runtime.paper.locking import PaperLockBusy, paper_mutation_lock
from app.agent_runtime.paper.orders import (
    DEFAULT_ACCOUNT_ID,
    _append_event,
    _order_intent,
    _write_risk_check,
)
from app.agent_runtime.paper.risk_settings import get_risk_settings
from app.config import settings as app_settings
from app.models.agent_runtime import ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperOrder,
    PaperOrderAuthorization,
)
from app.services.market_data import naive_utc
from app.services.paper_intraday_risk import evaluate_intraday_risk

logger = logging.getLogger(__name__)

MATCHING_MODEL = "snapshot-limit-v1"
MATCHING_ACTOR = "paper-engine"
#: Evidence collected earlier than this is not reused for a new fill round.
FACTS_MAX_AGE_SECONDS = 10
#: Risk blockers caused by missing/short-lived market evidence: keep waiting.
_TEMPORARY_RISK_REASONS = frozenset(
    {
        "stale_account_facts",
        "evidence_time_missing",
        "evidence_time_invalid",
        "outside_trading_session",
        "quote_missing",
        "quote_stock_mismatch",
        "quote_not_fresh",
        "quote_outside_trading_session",
        "quote_market_date_mismatch",
        "quote_market_time_invalid",
        "quote_age_out_of_bounds",
        "rules_missing",
        "rules_unverified",
        "rules_stock_mismatch",
        "rules_trade_date_mismatch",
        "security_not_eligible",
        "security_suspended",
        "market_coverage_missing",
        "participation_evidence_missing",
    }
)

_T = TypeVar("_T")


@dataclass(frozen=True)
class MatchingCycleSummary:
    """Counts and stable reasons for one intraday matching round."""

    processed: int = 0
    filled: int = 0
    expired: int = 0
    cancelled: int = 0
    skipped: int = 0
    settled: int = 0
    blockers: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()


@dataclass
class _Tally:
    processed: int = 0
    filled: int = 0
    expired: int = 0
    cancelled: int = 0
    skipped: int = 0
    settled: int = 0
    reasons: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    def skip(self, order_id: str | None, reason: str) -> None:
        self.skipped += 1
        self.reasons.append(f"{order_id or 'cycle'}:{reason}")

    def summary(self) -> MatchingCycleSummary:
        return MatchingCycleSummary(
            processed=self.processed,
            filled=self.filled,
            expired=self.expired,
            cancelled=self.cancelled,
            skipped=self.skipped,
            settled=self.settled,
            blockers=tuple(self.blockers),
            reasons=tuple(self.reasons),
        )


__all__ = ["MatchingCycleSummary", "MATCHING_MODEL", "run_intraday_matching_cycle"]


# ---------------------------------------------------------------------------
# time / transaction helpers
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


@contextmanager
def _mutating(db: Session):
    try:
        with paper_mutation_lock(db):
            yield
    except PaperLockBusy as exc:
        raise PaperLedgerBusy() from exc


def _run(db: Session, action: Callable[[], _T]) -> _T:
    with _mutating(db):
        try:
            value = action()
            db.commit()
        except Exception:
            db.rollback()
            raise
    return value


def _load_account(db: Session) -> PaperAccount:
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        raise PaperOrderNotExecutable("paper account is not initialized")
    return account


def _ensure_facts_age(facts: ExecutionFacts, now: datetime) -> str | None:
    observed = facts.observed_at
    if observed is None:
        return "execution_facts_time_missing"
    try:
        observed_at = _aware_utc(observed, "facts.observed_at")
    except (TypeError, ValueError):
        return "execution_facts_time_invalid"
    age = (now - observed_at).total_seconds()
    if age < 0 or age > FACTS_MAX_AGE_SECONDS:
        return "execution_facts_stale"
    return None


# ---------------------------------------------------------------------------
# per-order preconditions
# ---------------------------------------------------------------------------


def _authorization_problem(
    db: Session, order: PaperOrder, intent: OrderIntent, now: datetime
) -> str | None:
    """Fail closed unless one active, unconsumed, matching authorization exists."""

    authorization = (
        db.query(PaperOrderAuthorization)
        .filter(PaperOrderAuthorization.order_id == order.order_id)
        .one_or_none()
    )
    if authorization is None:
        return "authorization_missing"
    if authorization.status != "active":
        return f"authorization_{authorization.status}"
    if (
        authorization.expires_at is not None
        and _stored_utc(authorization.expires_at) <= now
    ):
        return "authorization_expired"
    if authorization.params_fingerprint != economic_fingerprint(intent):
        return "authorization_params_mismatch"
    return None


def _available_to_sell(
    account: AccountFacts, stock_code: str, order_id: str
) -> int:
    """Listed shares minus same-day buys and other active sell freezes."""

    holding = account.listed_positions.get(stock_code)
    listed = int(holding.listed_quantity) if holding is not None else 0
    bought_today = int(account.bought_today.get(stock_code, 0))
    frozen = sum(
        shares
        for held_order, (held_code, shares) in account.active_share_reservations.items()
        if held_code == stock_code and held_order != order_id
    )
    return max(0, listed - bought_today - frozen)


# ---------------------------------------------------------------------------
# risk termination
# ---------------------------------------------------------------------------


def _cancel_risk_blocked(
    db: Session,
    order: PaperOrder,
    reason: str,
    *,
    now: datetime,
) -> None:
    """Terminate with an explicit reason, release the freeze and raise an alert."""

    order.status = "cancelled"
    order.trigger_note = f"risk_blocked:{reason}"
    authorization = (
        db.query(PaperOrderAuthorization)
        .filter(PaperOrderAuthorization.order_id == order.order_id)
        .one_or_none()
    )
    if authorization is not None and authorization.status == "active":
        authorization.status = "revoked"
    approval = (
        db.get(ApprovalRecord, order.approval_id)
        if order.approval_id is not None
        else None
    )
    if approval is not None and approval.status in ("pending", "approved"):
        if approval.status == "pending":
            # An approved card keeps its human decision; only the status and
            # risk note are updated by the engine's termination.
            approval.decided_by = MATCHING_ACTOR
            approval.decided_at = naive_utc(now)
        approval.status = "expired"
        note = f"成交前复核未通过：{reason}"
        approval.risk_summary = (
            f"{approval.risk_summary}；{note}" if approval.risk_summary else note
        )
    release_reservation(db, order, reason=f"risk_blocked:{reason}", now=now)
    _append_event(
        db,
        order,
        "cancelled",
        {
            "actor": MATCHING_ACTOR,
            "reason": f"risk_blocked:{reason}",
            "matching_model": MATCHING_MODEL,
        },
    )
    _record_risk_block(db, order, reason, now=now)


def _record_risk_block(
    db: Session, order: PaperOrder, reason: str, *, now: datetime
) -> None:
    """Engine-status alert: visible in health/summary without a schema change."""

    account = _load_account(db)
    status = dict(account.engine_status_json or {})
    entry = {
        "order_id": order.order_id,
        "stock_code": order.stock_code,
        "reason": reason,
        "matching_model": MATCHING_MODEL,
        "at": _aware_utc(now).isoformat(),
    }
    recent = list(status.get("risk_blocks") or [])
    recent.append(entry)
    status["risk_blocks"] = recent[-20:]
    status["last_risk_block"] = entry
    account.engine_status_json = status
    db.flush()
    logger.warning(
        "paper order %s cancelled: risk_blocked:%s", order.order_id, reason
    )


# ---------------------------------------------------------------------------
# one order
# ---------------------------------------------------------------------------


def _process_order(
    db: Session,
    order: PaperOrder,
    facts: ExecutionFacts,
    qualification: QuoteQualification | None,
    *,
    now: datetime,
    tally: _Tally,
) -> None:
    if order.activated_at is None:
        tally.skip(order.order_id, "not_activated")
        return
    activated_at = _stored_utc(order.activated_at)
    if activated_at >= now:
        tally.skip(order.order_id, "activation_not_before_judgement")
        return
    if order.limit_price is None:
        tally.skip(order.order_id, "limit_price_missing")
        return
    if order.expires_at is not None and _stored_utc(order.expires_at) <= now:
        # Task 9 owns the expiry transition; matching must never fill after it.
        tally.skip(order.order_id, "order_expired")
        return
    try:
        intent = _order_intent(order)
    except (TypeError, ValueError, PaperOrderNotExecutable):
        tally.skip(order.order_id, "order_parameters_invalid")
        return

    if qualification is None:
        tally.skip(order.order_id, "quote_missing")
        return
    quote = facts.quotes.get(order.stock_code)
    if quote is None or quote.fingerprint != qualification.quote.fingerprint:
        tally.skip(order.order_id, "quote_evidence_missing")
        return

    authorization_problem = _authorization_problem(db, order, intent, now)
    if authorization_problem is not None:
        tally.skip(order.order_id, authorization_problem)
        return

    account = read_account_facts(db, now=now)
    available = (
        _available_to_sell(account, order.stock_code, order.order_id)
        if order.side == "sell"
        else None
    )
    decision = match_snapshot(
        intent,
        qualification,
        facts.rules.get(order.stock_code),
        activated_at=activated_at,
        now=now,
        available_to_sell=available,
    )
    if not decision.eligible:
        # Every eligibility gap is transient (a newer snapshot or a later
        # expiry decides the order); never cancel a freeze merely because one
        # round lacked market data.
        tally.skip(order.order_id, f"not_filled:{decision.reason}")
        return

    # Re-read the account and risk settings after matching; this is the state a
    # fill would settle against, and it also excludes this order's own freeze.
    account = read_account_facts(db, now=now)
    order_facts = replace(facts, account_revision=account.revision)
    settings = get_risk_settings(db)
    risk = evaluate_intraday_risk(
        intent,
        account,
        order_facts,
        settings,
        app_settings.PAPER_RISK_LIMITS,
        exclude_order_id=order.order_id,
        fill_price=decision.price,
    )
    extra = {
        "matching_model": MATCHING_MODEL,
        "fill_price": format(decision.price, "f") if decision.price is not None else None,
        "quote_kind": qualification.kind,
        "quote_reason": qualification.reason,
    }
    if not risk.allowed:
        if risk.reason_code in _TEMPORARY_RISK_REASONS:
            # Waiting is not a decision: do not grow the evidence tables once
            # per polling round while the market/account evidence is missing.
            tally.skip(order.order_id, f"risk_wait:{risk.reason_code}")
            return
        _write_risk_check(
            db,
            stage="pre_fill",
            intent=intent,
            decision=risk,
            facts=order_facts,
            account=account,
            settings=settings,
            actor=MATCHING_ACTOR,
            allowed=False,
            reason_code=risk.reason_code,
            order_id=order.order_id,
            run_id=order.run_id,
            extra=extra,
        )
        _cancel_risk_blocked(db, order, risk.reason_code, now=now)
        tally.cancelled += 1
        tally.reasons.append(f"{order.order_id}:risk_blocked:{risk.reason_code}")
        return

    check_row, quote_row = _write_risk_check(
        db,
        stage="pre_fill",
        intent=intent,
        decision=risk,
        facts=order_facts,
        account=account,
        settings=settings,
        actor=MATCHING_ACTOR,
        allowed=True,
        reason_code=risk.reason_code,
        order_id=order.order_id,
        run_id=order.run_id,
        extra=extra,
    )
    if quote_row is None:  # pragma: no cover - guarded by the fact match above
        tally.skip(order.order_id, "quote_evidence_missing")
        return
    paper_ledger.record_fill(
        db,
        order,
        price=decision.price,
        quote_id=quote_row.id,
        risk_check_id=check_row.id,
        now=now,
    )
    tally.filled += 1


# ---------------------------------------------------------------------------
# public entry
# ---------------------------------------------------------------------------


def run_intraday_matching_cycle(
    db: Session,
    *,
    facts: ExecutionFacts,
    qualifications: Mapping[str, QuoteQualification],
    now: datetime,
    clock: Callable[[], datetime] | None = None,
) -> MatchingCycleSummary:
    """Match open intraday orders from causal snapshots inside one transaction.

    The judgement time is read **after** the account lock is acquired.  Quotes
    collected before a slow lock wait may be older than the entry point
    assumed; ``clock`` lets the engine supply its controllable clock while
    every test still gets a deterministic value.  Without ``clock`` the
    explicit ``now`` remains the fallback for legacy/deterministic callers.
    """

    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")
    if not isinstance(qualifications, Mapping):
        raise TypeError("qualifications must be a mapping")
    fallback = _aware_utc(now)

    def action() -> MatchingCycleSummary:
        judgement = _aware_utc(clock()) if clock is not None else fallback
        return _cycle_locked(db, facts, qualifications, judgement)

    return _run(db, action)


def _cycle_locked(
    db: Session,
    facts: ExecutionFacts,
    qualifications: Mapping[str, QuoteQualification],
    now: datetime,
) -> MatchingCycleSummary:
    tally = _Tally()
    account = _load_account(db)
    if account.execution_mode != "intraday_snapshot":
        raise PaperModeConflict(
            "account execution mode is not intraday_snapshot; use the daily cycle"
        )

    # The evidence must have been collected for the account state we are about
    # to trade.  A mismatch means another writer changed cash/positions/freezes
    # after the facts were built: skip and let the caller refresh.
    if int(facts.account_revision) != int(account.revision or 0):
        tally.skip(
            None,
            "stale_account_facts:"
            f"facts={int(facts.account_revision)} account={int(account.revision or 0)}",
        )
        return tally.summary()

    stale = _ensure_facts_age(facts, now)
    if stale is not None:
        tally.skip(None, stale)
        return tally.summary()

    # Equity entitlement registration and due settlement always precede new
    # execution.  Any unresolved/coverage blocker stops new fills but leaves
    # cancellation/expiry available (Task 9).
    settlement = settle_corporate_actions(db, facts.actions, now=now)
    tally.settled = int(settlement.processed)
    if settlement.blockers:
        tally.blockers.extend(settlement.blockers)
        return tally.summary()

    db.flush()
    db.refresh(account)
    if bool(account.paused):
        tally.skip(None, "paper_paused")
        return tally.summary()

    open_orders = (
        db.query(PaperOrder.order_id)
        .filter(
            PaperOrder.execution_mode == "intraday_snapshot",
            PaperOrder.status == "open",
        )
        .order_by(PaperOrder.activated_at.asc(), PaperOrder.id.asc())
        .all()
    )
    for (order_id,) in open_orders:
        # Every order sees the account produced by the previous fill/cancel.
        db.expire_all()
        order = (
            db.query(PaperOrder)
            .filter(PaperOrder.order_id == order_id)
            .one_or_none()
        )
        if order is None or order.status != "open":
            continue
        tally.processed += 1
        _process_order(
            db,
            order,
            facts,
            qualifications.get(order.stock_code),
            now=now,
            tally=tally,
        )
    return tally.summary()
