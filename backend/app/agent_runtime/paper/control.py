"""The single paper engine: leader election, recovery, modes, pause and expiry.

Design 4, 6.1, 11.

* :func:`paper_runner_leader` gives one polling leader per database.  A
  follower never fetches quotes or writes fills; all short accounting
  mutations continue to use :func:`paper.mutation_lock.paper_mutation_lock`.
* :func:`recover_paper_account` audits the ledger, expires the previous
  session's intraday orders/authorizations, settles already-due verified
  entitlements and starts a fresh quote baseline.  It never invents offline
  fills.  An inconsistent ledger persists a blocker and stops new execution
  while queries/cancellation stay available.
* :func:`set_execution_mode` and :func:`set_trading_state` own the account
  lock and one transaction.  Mode changes require no in-flight order; enabling
  intraday writes ``ledger_start_at`` before settling; receivables/pending
  shares/unresolved actions prevent switching back to the daily model.
* :func:`expire_intraday_orders` implements the 15:00 / cross-day expiry and
  synchronises authorizations, freezes and ``ApprovalRecord`` rows so no card
  can be approved again.
* :func:`run_paper_engine_cycle` is serial (one cycle at a time), fetches facts
  outside the ledger lock and re-judges freshness inside it.

Nothing here performs network I/O unless the caller supplies/omits a facts
loader on :func:`run_paper_engine_cycle`; the default loader is the evidence
adapter.
"""

from __future__ import annotations

import logging
import os
import threading
from contextlib import contextmanager
from dataclasses import is_dataclass, replace
from datetime import date, datetime, time, timezone
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    ExecutionFacts,
    QuoteEvidence,
    QuoteQualification,
    ReplayAudit,
    hard_accounting_blockers,
    is_soft_accounting_blocker,
)
from app.agent_runtime.paper.corporate_actions import (
    corporate_action_blockers,
    settle_corporate_actions,
)
from app.agent_runtime.paper.errors import (
    PaperCorporateActionUnresolved,
    PaperHistoricalCompanyActionsRequired,
    PaperLedgerBusy,
    PaperModeConflict,
    PaperOrderNotExecutable,
)
from app.agent_runtime.paper.intraday_rules import qualify_quote, trading_date
from app.agent_runtime.paper.ledger import (
    audit_paper_ledger,
    release_reservation,
)
from app.agent_runtime.paper.locking import (
    PaperLockBusy,
    paper_mutation_lock,
    runner_leader_lock,
)
from app.agent_runtime.paper.matching import (
    MatchingCycleSummary,
    run_intraday_matching_cycle,
)
from app.domain.paper import EngineHealth, PaperControlView
from app.models.agent_runtime import ApprovalRecord
from app.agent_runtime.paper.money import money
from app.models.paper_trading import (
    PaperAccount,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderEvent,
    PaperOrderReservation,
    PaperPosition,
)
from app.services.market_data import naive_utc

logger = logging.getLogger(__name__)

DEFAULT_ACCOUNT_ID = "default"
SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE = time(15, 0)
ENGINE_ACTOR = "paper-engine"
IN_FLIGHT_STATUSES = ("pending_approval", "approved", "open")
#: An elected engine publishes a heartbeat every round (3s intraday, 60s
#: daily).  A heartbeat older than this means the process is gone and health
#: must stop claiming a live leader.
LEADER_STALE_SECONDS = 120.0

_leader = threading.local()
_cycle_guard = threading.Lock()
_baselines: dict[str, QuoteEvidence] = {}
_baselines_guard = threading.Lock()

__all__ = [
    "LEADER_STALE_SECONDS",
    "expire_intraday_orders",
    "is_runner_leader",
    "cycle_stock_codes",
    "paper_runner_leader",
    "read_engine_health",
    "record_engine_error",
    "recover_paper_account",
    "reset_quote_baselines",
    "run_paper_engine_cycle",
    "set_execution_mode",
    "set_trading_state",
]


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _stored_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _actor(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("an authenticated actor is required")
    resolved = value.strip()
    if len(resolved) > 100:
        raise ValueError("actor is too long")
    return resolved


def _mode(value: str) -> Literal["daily_open", "intraday_snapshot"]:
    if value not in ("daily_open", "intraday_snapshot"):
        raise ValueError(f"unsupported execution mode: {value!r}")
    return value  # type: ignore[return-value]


@contextmanager
def _mutating(db: Session):
    try:
        with paper_mutation_lock(db):
            yield
    except PaperLockBusy as exc:
        raise PaperLedgerBusy() from exc


def _run(db: Session, action: Callable[[], Any]) -> Any:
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


def _status(account: PaperAccount) -> dict[str, Any]:
    value = account.engine_status_json
    return dict(value) if isinstance(value, dict) else {}


def _view(account: PaperAccount, blockers: list[str]) -> PaperControlView:
    return PaperControlView(
        execution_mode=account.execution_mode,
        paused=bool(account.paused),
        revision=int(account.revision or 0),
        blockers=sorted(set(value for value in blockers if value)),
    )


def _is_soft(blocker: str) -> bool:
    return is_soft_accounting_blocker(blocker)


def _hard(blockers) -> list[str]:
    # Soft asset blockers stay visible but do not make a valuation incomplete.
    return hard_accounting_blockers(blockers)


def _persist_status(
    account: PaperAccount, mutate: Callable[[dict[str, Any]], None]
) -> None:
    """Rewrite engine status without touching the economic revision."""

    status = _status(account)
    mutate(status)
    account.engine_status_json = status


def current_baseline_epoch(db: Session) -> int:
    """Persisted generation counter for in-process quote baselines.

    Pause/resume, mode enablement and recovery bump the epoch.  A polling
    leader compares it every round, so an API worker can force the leader to
    forget its previous baselines even though they live in another process.
    """

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        return 0
    return int(_status(account).get("baseline_epoch") or 0)


def ledger_inconsistent(db: Session) -> bool:
    """True while the last audit found materialized/replayed differences."""

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    return bool(_status(account).get("ledger_inconsistent")) if account else False


# ---------------------------------------------------------------------------
# leader election
# ---------------------------------------------------------------------------


def is_runner_leader() -> bool:
    """Whether this process currently holds the polling leader lock."""

    return bool(getattr(_leader, "active", False))


@contextmanager
def paper_runner_leader(db: Session):
    """Elect exactly one polling process per normalised database identity."""

    with runner_leader_lock(db) as leader:
        previous = getattr(_leader, "active", False)
        _leader.active = bool(leader)
        try:
            yield bool(leader)
        finally:
            _leader.active = previous


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def read_engine_health(
    db: Session, *, now: datetime | None = None
) -> EngineHealth:
    """Read persisted engine/accounting health; never mutates the ledger.

    ``leader`` is only true while a heartbeat is still fresh (or the caller is
    inside the leader context), so a crashed process cannot leave the flag
    permanently set.
    """

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        return EngineHealth(leader=False)
    status = _status(account)
    runner = status.get("runner") if isinstance(status.get("runner"), dict) else {}
    runner = dict(runner or {})
    market_times = {
        str(code): parsed
        for code, value in (runner.get("market_times") or {}).items()
        if (parsed := _parse_time(value)) is not None
    }
    anomalies = [str(value) for value in (status.get("anomalies") or [])][-20:]
    accounting_blockers = sorted(
        set(str(value) for value in (status.get("accounting_blockers") or []))
        | set(_hard(corporate_action_blockers(db)))
    )
    skip_counts = {
        str(key): int(value or 0)
        for key, value in (runner.get("skip_reasons") or {}).items()
    }
    at = _aware_utc(now) if now is not None else datetime.now(timezone.utc)
    heartbeat = _parse_time(runner.get("heartbeat_at"))
    heartbeat_fresh = (
        heartbeat is not None
        and (at - heartbeat).total_seconds() <= LEADER_STALE_SECONDS
    )
    return EngineHealth(
        # ``leader`` reports that an elected engine has published a *fresh*
        # heartbeat; the transient process flag also covers a caller inside
        # the leader context (for example an immediate post-cycle assertion).
        leader=is_runner_leader() or bool(runner.get("leader") and heartbeat_fresh),
        last_received_at=_parse_time(runner.get("last_received_at")),
        last_success_at=_parse_time(runner.get("last_success_at")),
        market_times=market_times,
        anomalies=anomalies,
        recovery_required=bool(
            status.get("recovery_required") or accounting_blockers
        ),
        accounting_blockers=accounting_blockers,
        skipped=skip_counts,
        skip_reasons=sorted(skip_counts),
    )


def _record_engine_round(
    db: Session,
    *,
    mode: str,
    now: datetime,
    summary: Any | None = None,
    facts: ExecutionFacts | None = None,
    error: BaseException | None = None,
) -> None:
    """Heartbeat/health write; deliberately does not bump ``revision``."""

    def mutate(status: dict[str, Any]) -> None:
        runner = dict(status.get("runner") or {})
        runner.update(
            {
                "leader": True,
                "pid": os.getpid(),
                "heartbeat_at": _aware_utc(now).isoformat(),
                "mode": mode,
            }
        )
        if facts is not None:
            received = [
                _aware_utc(quote.received_at)
                for quote in facts.quotes.values()
                if quote.received_at is not None
            ]
            # A round that fetched no security still received a (possibly
            # empty) provider envelope; record the round time so health can
            # distinguish "no data" from "engine never ran".
            runner["last_received_at"] = (
                max(received).isoformat()
                if received
                else _aware_utc(now).isoformat()
            )
            market_times = dict(runner.get("market_times") or {})
            market_times.update(
                {
                    code: _aware_utc(quote.market_at).isoformat()
                    for code, quote in facts.quotes.items()
                    if quote.market_at is not None
                }
            )
            # Only securities that still need evidence stay in health.  A
            # fully sold position with no active order must not keep a stale
            # market time forever.
            keep = cycle_stock_codes(db)
            runner["market_times"] = {
                code: stamp
                for code, stamp in market_times.items()
                if code in keep
            }
        if summary is not None:
            # ``last_success_at`` is evidence of a round that actually
            # executed; a blocked round still updates the heartbeat and the
            # cycle counters but is not a success.
            blocked = bool(
                summary.get("blockers")
                if isinstance(summary, dict)
                else getattr(summary, "blockers", ())
            )
            if not blocked:
                runner["last_success_at"] = _aware_utc(now).isoformat()
            if isinstance(summary, dict):
                counts = summary
                reasons = ()
                blockers: list[str] = []
            else:
                counts = {
                    "processed": int(getattr(summary, "processed", 0)),
                    "filled": int(getattr(summary, "filled", 0)),
                    "expired": int(getattr(summary, "expired", 0)),
                    "cancelled": int(getattr(summary, "cancelled", 0)),
                    "skipped": int(getattr(summary, "skipped", 0)),
                    "settled": int(getattr(summary, "settled", 0)),
                }
                reasons = tuple(getattr(summary, "reasons", ()))
                blockers = list(getattr(summary, "blockers", ()))
            runner["last_cycle_at"] = _aware_utc(now).isoformat()
            runner["last_cycle"] = counts
            skipped = {
                str(key): int(value or 0)
                for key, value in (runner.get("skip_reasons") or {}).items()
            }
            for reason in reasons:
                key = str(reason)
                if ":" in key:
                    key = key.split(":", 1)[1]
                skipped[key] = skipped.get(key, 0) + 1
            runner["skip_reasons"] = dict(
                sorted(skipped.items(), key=lambda item: (-item[1], item[0]))[:20]
            )
            if blockers:
                runner["last_blockers"] = blockers[-20:]
        if error is not None:
            anomalies = list(status.get("anomalies") or [])
            anomalies.append(
                f"{_aware_utc(now).isoformat()} {type(error).__name__}: {error}"
            )
            status["anomalies"] = anomalies[-20:]
            runner["last_error"] = f"{type(error).__name__}: {error}"
        status["runner"] = runner

    try:
        with paper_mutation_lock(db):
            account = (
                db.query(PaperAccount)
                .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
                .one_or_none()
            )
            if account is None:
                return
            _persist_status(account, mutate)
            db.commit()
    except PaperLockBusy:
        db.rollback()
        logger.debug("paper engine heartbeat skipped: ledger lock busy")
    except Exception:  # health must never break the execution loop
        db.rollback()
        logger.exception("paper engine heartbeat failed")


# ---------------------------------------------------------------------------
# quote baselines
# ---------------------------------------------------------------------------


def reset_quote_baselines() -> None:
    """Clear in-process baselines; the next round can only establish a new one."""

    with _baselines_guard:
        _baselines.clear()


def _qualify_quotes(
    facts: ExecutionFacts, now: datetime
) -> dict[str, QuoteQualification]:
    qualifications: dict[str, QuoteQualification] = {}
    with _baselines_guard:
        for code, quote in sorted(facts.quotes.items()):
            previous = _baselines.get(code)
            try:
                qualification = qualify_quote(previous, quote, now=now)
            except (TypeError, ValueError):
                logger.warning("invalid paper quote evidence for %s", code)
                continue
            if qualification.kind in ("baseline", "reset", "advance"):
                _baselines[code] = quote
            qualifications[code] = qualification
    return qualifications


# ---------------------------------------------------------------------------
# expiry and approval synchronisation
# ---------------------------------------------------------------------------


def _synchronise_approval(
    db: Session, order: PaperOrder, *, reason: str, now: datetime
) -> None:
    if order.approval_id is None:
        return
    approval = db.get(ApprovalRecord, order.approval_id)
    if approval is None or approval.status not in ("pending", "approved"):
        return
    if approval.status == "pending":
        approval.decided_by = ENGINE_ACTOR
        approval.decided_at = naive_utc(now)
    # An already-approved card keeps the human decision (decided_by/decided_at)
    # as the record; only its status becomes expired.
    approval.status = "expired"
    note = f"委托已到期：{reason}"
    approval.risk_summary = (
        f"{approval.risk_summary}；{note}" if approval.risk_summary else note
    )


def _append_event(
    db: Session, order: PaperOrder, event_type: str, detail: dict[str, Any]
) -> None:
    db.flush()
    highest = (
        db.query(PaperOrderEvent.seq)
        .filter(PaperOrderEvent.order_id == order.order_id)
        .order_by(PaperOrderEvent.seq.desc())
        .limit(1)
        .scalar()
        or 0
    )
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=int(highest) + 1,
            event_type=event_type,
            detail_json=detail,
        )
    )
    db.flush()


def _order_is_due(order: PaperOrder, now: datetime, today: date) -> str | None:
    """Return an expiry reason when the intraday order/authorization is due."""

    created = _stored_utc(order.created_at) if order.created_at is not None else None
    activated = (
        _stored_utc(order.activated_at) if order.activated_at is not None else None
    )
    if order.trade_date:
        try:
            order_day = date.fromisoformat(order.trade_date)
        except ValueError:
            order_day = None
        if order_day is not None and order_day < today:
            return "previous_session_expiry"
    for stamp in (activated, created):
        if stamp is not None and trading_date(stamp) < today:
            return "previous_session_expiry"
    if order.expires_at is not None and _stored_utc(order.expires_at) <= now:
        return "daily_expiry"
    local_time = _aware_utc(now).astimezone(SHANGHAI).time()
    if local_time >= MARKET_CLOSE and (
        (order.trade_date == today.isoformat()) or (created and trading_date(created) == today)
    ):
        return "daily_expiry"
    return None


def _expire_locked(db: Session, now: datetime) -> int:
    account = _load_account(db)
    now = _aware_utc(now)
    today = trading_date(now)
    db.flush()

    changed = 0
    orders = (
        db.query(PaperOrder)
        .filter(
            PaperOrder.execution_mode == "intraday_snapshot",
            PaperOrder.status.in_(IN_FLIGHT_STATUSES),
        )
        .order_by(PaperOrder.id.asc())
        .all()
    )
    for order in orders:
        reason = _order_is_due(order, now, today)
        if reason is None:
            continue
        reservation = (
            db.query(PaperOrderReservation)
            .filter(PaperOrderReservation.order_id == order.order_id)
            .one_or_none()
        )
        had_active_reservation = bool(reservation and reservation.status == "active")
        release_reservation(db, order, reason=reason, now=now)
        order.status = "expired"
        order.trigger_note = f"expired:{reason}"
        authorization = (
            db.query(PaperOrderAuthorization)
            .filter(PaperOrderAuthorization.order_id == order.order_id)
            .one_or_none()
        )
        if authorization is not None and authorization.status == "active":
            authorization.status = "expired"
        _synchronise_approval(db, order, reason=reason, now=now)
        _append_event(
            db,
            order,
            "expired",
            {
                "actor": ENGINE_ACTOR,
                "reason": reason,
                "expires_at": (
                    _stored_utc(order.expires_at).isoformat()
                    if order.expires_at is not None
                    else None
                ),
            },
        )
        if not had_active_reservation:
            account.revision = int(account.revision or 0) + 1
        changed += 1

    # Authorizations can outlive an order row only through a partial legacy
    # state; still fail closed and mark them expired.
    changed_authorization = False
    for authorization in (
        db.query(PaperOrderAuthorization)
        .filter(PaperOrderAuthorization.status == "active")
        .all()
    ):
        if authorization.expires_at is not None and _stored_utc(
            authorization.expires_at
        ) <= now:
            authorization.status = "expired"
            changed_authorization = True
    if changed_authorization:
        account.revision = int(account.revision or 0) + 1

    db.flush()
    return changed


def expire_intraday_orders(db: Session, *, now: datetime) -> int:
    """Expire intraday orders/authorizations due at 15:00 or across a day.

    Runs independently from pause: cancellation and expiry remain available
    while the account is paused.  Daily orders keep their existing schedule.
    """

    at = _aware_utc(now)
    return _run(db, lambda: _expire_locked(db, at))


# ---------------------------------------------------------------------------
# recovery
# ---------------------------------------------------------------------------


def _facts_blockers(facts: ExecutionFacts) -> list[str]:
    blockers = [
        f"corporate_action_coverage_missing:{code}"
        for code in sorted(facts.actions.missing)
    ]
    blockers.extend(
        f"corporate_action_unresolved:{reason}"
        for reason in facts.actions.unresolved_reasons
    )
    return blockers


def recover_paper_account(
    db: Session, *, facts: ExecutionFacts, now: datetime
) -> ReplayAudit:
    """Audit, expire, settle already-due entitlements and rebase quotes.

    The caller supplies evidence collected outside the lock.  Expiry commits
    even when the audit fails (queries/cancellation stay available), while new
    settlement/execution is blocked by a persisted accounting blocker.
    """

    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")
    at = _aware_utc(now)

    def action() -> ReplayAudit:
        account = _load_account(db)
        audit = audit_paper_ledger(db)
        expired = _expire_locked(db, at)
        settled = 0
        settlement_blockers: list[str] = []
        if account.execution_mode == "intraday_snapshot" and audit.ok:
            settlement = settle_corporate_actions(db, facts.actions, now=at)
            settled = int(settlement.processed)
            settlement_blockers = list(settlement.blockers)

        accounting = list(audit.blockers)
        if not audit.ok:
            accounting.append("ledger_inconsistent")
            accounting.extend(audit.differences)
        accounting.extend(_facts_blockers(facts))
        accounting.extend(_hard(settlement_blockers))
        accounting.extend(_hard(corporate_action_blockers(db)))
        accounting = sorted(set(accounting))

        def mutate(status: dict[str, Any]) -> None:
            status["recovery"] = {
                "at": at.isoformat(),
                "ok": bool(audit.ok),
                "differences": list(audit.differences),
                "blockers": list(audit.blockers),
                "expired": expired,
                "settled": settled,
            }
            status["accounting_blockers"] = accounting
            status["recovery_required"] = bool(accounting)
            status["ledger_inconsistent"] = not audit.ok
            # Recovery always starts a new baseline generation.
            status["baseline_epoch"] = int(status.get("baseline_epoch") or 0) + 1
            # Recovery facts include the orders that are about to expire; keep
            # their per-security market times visible in engine health.
            runner = dict(status.get("runner") or {})
            market_times = dict(runner.get("market_times") or {})
            market_times.update(
                {
                    code: _aware_utc(quote.market_at).isoformat()
                    for code, quote in facts.quotes.items()
                    if quote.market_at is not None
                }
            )
            if market_times:
                runner["market_times"] = market_times
            received = [
                _aware_utc(quote.received_at)
                for quote in facts.quotes.values()
                if quote.received_at is not None
            ]
            if received:
                runner["last_received_at"] = max(received).isoformat()
            status["runner"] = runner

        _persist_status(account, mutate)
        reset_quote_baselines()
        db.flush()
        return audit

    return _run(db, action)


# ---------------------------------------------------------------------------
# mode and trading state
# ---------------------------------------------------------------------------


def _no_in_flight_order(db: Session) -> PaperOrder | None:
    return (
        db.query(PaperOrder)
        .filter(PaperOrder.status.in_(IN_FLIGHT_STATUSES))
        .order_by(PaperOrder.id.asc())
        .first()
    )


def _enable_blockers(db: Session, facts: ExecutionFacts) -> list[str]:
    blockers: list[str] = []
    audit = audit_paper_ledger(db)
    if not audit.ok:
        blockers.append("ledger_inconsistent")
        blockers.extend(audit.differences)
        blockers.extend(audit.blockers)
    blockers.extend(_facts_blockers(facts))
    blockers.extend(_hard(corporate_action_blockers(db)))
    for position in db.query(PaperPosition).order_by(PaperPosition.stock_code.asc()):
        if int(position.quantity or 0) <= 0 and int(position.pending_quantity or 0) <= 0:
            continue
        rule = facts.rules.get(position.stock_code)
        if rule is None or not rule.verified:
            blockers.append(f"position_rules_unverified:{position.stock_code}")
    return sorted(set(blockers))


def set_execution_mode(
    db: Session,
    mode: Literal["daily_open", "intraday_snapshot"],
    *,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
    acknowledge_historical_company_actions: bool = False,
) -> PaperControlView:
    """Switch modes only when nothing is in flight, in one account transaction.

    On the first intraday enablement, company-action terms whose record date
    predates the proposed ``ledger_start_at`` are legacy: the old accounting
    never credited them.  They are never backfilled silently.  Without the
    explicit acknowledgment the call returns the exact exclusion list; with it
    the terms are excluded, the exclusion is persisted in ``engine_status_json``
    and the normal enablement checks continue.
    """

    target = _mode(mode)
    who = _actor(actor)
    at = _aware_utc(now)
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")

    def action() -> PaperControlView:
        account = _load_account(db)
        if account.execution_mode == target:
            return _view(account, corporate_action_blockers(db))

        moving = _no_in_flight_order(db)
        if moving is not None:
            raise PaperModeConflict(
                "mode_switch_blocked:in_flight_orders:"
                f"{moving.order_id}:{moving.status}"
            )

        corporate = corporate_action_blockers(db)
        if target == "intraday_snapshot":
            blockers = _enable_blockers(db, facts)
            if blockers:
                raise PaperCorporateActionUnresolved(
                    "mode_switch_blocked:" + ";".join(blockers)
                )
            first_enable = account.ledger_start_at is None
            proposed_start = at.astimezone(SHANGHAI).date()
            historical = (
                sorted(
                    (
                        term
                        for term in facts.actions.terms
                        if term.record_date < proposed_start
                    ),
                    key=lambda term: (
                        term.record_date,
                        term.ex_date,
                        term.stock_code,
                        term.action_type,
                    ),
                )
                if first_enable
                else []
            )
            excluded_payload: dict[str, Any] | None = None
            if historical and not acknowledge_historical_company_actions:
                raise PaperHistoricalCompanyActionsRequired(
                    [
                        {
                            "stock_code": term.stock_code,
                            "record_date": term.record_date.isoformat(),
                            "ex_date": term.ex_date.isoformat(),
                            "action_type": term.action_type,
                            "business_key": term.business_key,
                        }
                        for term in historical
                    ]
                )
            if first_enable and acknowledge_historical_company_actions:
                excluded_payload = {
                    "items": [
                        {
                            "stock_code": term.stock_code,
                            "record_date": term.record_date.isoformat(),
                            "ex_date": term.ex_date.isoformat(),
                            "action_type": term.action_type,
                            "business_key": term.business_key,
                        }
                        for term in historical
                    ],
                    "acknowledged_by": who,
                    "acknowledged_at": at.isoformat(),
                    "ledger_start_at": naive_utc(at).isoformat(),
                    # Persisted keys make the exclusion survive later cycles,
                    # whose coverage window can load the same term again.
                    "keys": sorted({term.business_key for term in historical}),
                }
            # Design 4/9.2: the accounting start is written before settlement;
            # the entitlement machinery refuses to backfill legacy money.
            if first_enable:
                account.ledger_start_at = naive_utc(at)
                db.flush()
            settlement_bundle = facts.actions
            if historical:
                excluded_keys = {term.business_key for term in historical}
                settlement_bundle = replace(
                    facts.actions,
                    terms=tuple(
                        term
                        for term in facts.actions.terms
                        if term.business_key not in excluded_keys
                    ),
                )
            settlement = settle_corporate_actions(db, settlement_bundle, now=at)
            remaining = _hard(
                list(settlement.blockers) + corporate_action_blockers(db)
            )
            if remaining:
                raise PaperCorporateActionUnresolved(
                    "mode_switch_blocked:" + ";".join(sorted(set(remaining)))
                )
            account.execution_mode = target
            account.revision = int(account.revision or 0) + 1

            def mutate(status: dict[str, Any]) -> None:
                status["control"] = {
                    "execution_mode": target,
                    "mode_changed_by": who,
                    "mode_changed_at": at.isoformat(),
                }
                status["baseline_epoch"] = int(status.get("baseline_epoch") or 0) + 1
                if excluded_payload is not None:
                    status["historical_company_actions_excluded"] = excluded_payload

            _persist_status(account, mutate)
            reset_quote_baselines()
            db.flush()
            soft = [value for value in corporate_action_blockers(db) if _is_soft(value)]
            return _view(account, soft)

        blockers = sorted(set(corporate) | set(_facts_blockers(facts)))
        if blockers:
            raise PaperCorporateActionUnresolved(
                "mode_switch_blocked:" + ";".join(blockers)
            )
        # The daily model has no recovery/audit loop of its own.  A drifted
        # projection must not be able to escape the intraday accounting view by
        # switching back to daily_open: audit the current ledger inside the same
        # account lock/transaction instead of trusting a possibly stale status.
        audit = audit_paper_ledger(db)
        if not audit.ok:
            ledger_blockers = sorted(
                {"ledger_inconsistent", *audit.differences, *audit.blockers}
            )
            raise PaperModeConflict(
                "mode_switch_blocked:" + ";".join(ledger_blockers)
            )
        account.execution_mode = target
        account.revision = int(account.revision or 0) + 1
        _persist_status(
            account,
            lambda status: status.update(
                {
                    "control": {
                        "execution_mode": target,
                        "mode_changed_by": who,
                        "mode_changed_at": at.isoformat(),
                    }
                }
            ),
        )
        reset_quote_baselines()
        db.flush()
        return _view(account, [])

    return _run(db, action)


def set_trading_state(
    db: Session, paused: bool, *, actor: str, now: datetime
) -> PaperControlView:
    """Persist pause/resume; resuming never clears accounting blockers."""

    who = _actor(actor)
    at = _aware_utc(now)
    desired = bool(paused)

    def action() -> PaperControlView:
        account = _load_account(db)
        if bool(account.paused) != desired:
            account.paused = desired
            account.revision = int(account.revision or 0) + 1
        def mutate(status: dict[str, Any]) -> None:
            status["trading_state"] = {
                "paused": desired,
                "actor": who,
                "at": at.isoformat(),
            }
            if not desired:
                # Resuming forces a new baseline generation.  The counter is
                # persisted so a polling leader in another process notices it.
                status["baseline_epoch"] = int(status.get("baseline_epoch") or 0) + 1

        _persist_status(account, mutate)
        if not desired:
            # Accounting and corporate-action blockers remain untouched and
            # still stop fills.
            reset_quote_baselines()
        db.flush()
        return _view(account, corporate_action_blockers(db))

    return _run(db, action)


# ---------------------------------------------------------------------------
# one engine cycle
# ---------------------------------------------------------------------------


def _open_entitlement_codes(db: Session) -> set[str]:
    """Securities with an entitlement that still has a stage to settle.

    ``receivable_cash``/``pending_shares`` only reflect the ex-date stages that
    have already run.  An entitlement booked at the record date but not yet at
    its ex-date still reports zero amounts (and its projection status may even
    read "settled"), so stage events must decide whether the security stays in
    the evidence/settlement set.  A security sold before the ex-date would
    otherwise silently lose its receivable.
    """

    recorded: dict[str, set[str]] = {}
    for business_key, stage in db.query(
        PaperCorporateActionEvent.business_key,
        PaperCorporateActionEvent.stage,
    ).all():
        recorded.setdefault(str(business_key), set()).add(str(stage))

    codes: set[str] = set()
    for entitlement in db.query(PaperCorporateEntitlement).all():
        if (
            money(entitlement.receivable_cash) > 0
            or int(entitlement.pending_shares or 0) > 0
        ):
            codes.add(entitlement.stock_code)
            continue
        if entitlement.status == "unresolved":
            # Reconciliation owns this row; settlement must not touch it.
            continue
        stages = recorded.get(entitlement.business_key, set())
        if "entitlement" not in stages or "ex_date_receivable" not in stages:
            codes.add(entitlement.stock_code)
            continue
        if entitlement.action_type == "cash_dividend":
            if entitlement.pay_date is not None and "cash_settled" not in stages:
                codes.add(entitlement.stock_code)
        elif entitlement.listing_date is not None and "shares_listed" not in stages:
            codes.add(entitlement.stock_code)
    return codes


def cycle_stock_codes(db: Session) -> set[str]:
    """Securities the engine must keep loading evidence for.

    Outstanding receivables/pending shares and entitlements with unfinished
    stages outlive the position row (a full sale before the ex/pay date
    deletes it).  They stay in the set so the remaining stage can still settle
    and the account is not blocked forever by an un-settleable entitlement.
    """

    codes = {
        position.stock_code
        for position in db.query(PaperPosition).all()
        if int(position.quantity or 0) > 0 or int(position.pending_quantity or 0) > 0
    }
    codes |= {
        order.stock_code
        for order in db.query(PaperOrder)
        .filter(
            PaperOrder.execution_mode == "intraday_snapshot",
            PaperOrder.status.in_(IN_FLIGHT_STATUSES),
        )
        .all()
    }
    codes |= _open_entitlement_codes(db)
    return codes


def _default_clock() -> datetime:
    return datetime.now(timezone.utc)


def _with_expired(summary: Any, expired: int) -> Any:
    """Carry the expiry count of this round into the matching summary."""

    if not expired:
        return summary
    if isinstance(summary, dict):
        return {
            **summary,
            "expired": int(summary.get("expired", 0) or 0) + int(expired),
        }
    if is_dataclass(summary) and not isinstance(summary, type):
        return replace(
            summary,
            expired=int(getattr(summary, "expired", 0) or 0) + int(expired),
        )
    return summary


def _account_mode(db: Session) -> str:
    """Actual execution mode for an error fallback (never hard-coded)."""

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    return account.execution_mode if account is not None else "daily_open"


def record_engine_error(
    db: Session, *, error: BaseException, now: datetime
) -> None:
    """Best-effort anomaly/last-error write without changing the revision."""

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    # Report the mode the engine was actually running; only a missing account
    # falls back to the platform default.
    mode = account.execution_mode if account is not None else "daily_open"
    _record_engine_round(db, mode=mode, now=_aware_utc(now), error=error)


def run_paper_engine_cycle(
    db: Session,
    *,
    clock: Callable[[], datetime] | None = None,
    facts_loader: Callable[[Session, set[str], datetime], ExecutionFacts] | None = None,
    matching_cycle: Callable[..., Any] | None = None,
    recover: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run exactly one serial engine round.

    Quotes/actions are fetched outside the ledger lock; the matching cycle then
    re-reads the judgement time under the lock, so a slow fetch or lock wait
    cannot authorize stale evidence.  Only one round can be in flight, which
    prevents request timeouts from stacking another polling round.
    """

    with _cycle_guard:
        resolve_now = clock or (lambda: now or _default_clock())
        mode: str | None = None
        try:
            account = (
                db.query(PaperAccount)
                .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
                .one_or_none()
            )
            if account is None:
                from app.agent_runtime.paper.service import ensure_account

                account = ensure_account(db)
            mode = account.execution_mode
            loader = facts_loader
            facts_clock = clock or _default_clock
            if loader is None:
                from app.agent_runtime.paper.evidence import load_execution_facts

                def loader(session, stock_codes, *, now):  # noqa: F811
                    return load_execution_facts(
                        session, stock_codes, now=now, clock=facts_clock
                    )

            if mode != "intraday_snapshot":
                if recover:
                    at = _aware_utc(resolve_now())
                    loaded = loader(db, cycle_stock_codes(db), now=at)
                    recover_paper_account(db, facts=loaded, now=at)
                if ledger_inconsistent(db):
                    at = _aware_utc(resolve_now())
                    blocked = MatchingCycleSummary(blockers=("ledger_inconsistent",))
                    _record_engine_round(db, mode=mode, now=at, summary=blocked)
                    return {
                        "mode": mode,
                        "summary": blocked,
                        "qualified": {},
                        "skipped": {},
                    }
                from app.agent_runtime.paper.service import run_matching_cycle

                daily = run_matching_cycle(db)
                at = _aware_utc(resolve_now())
                _record_engine_round(db, mode=mode, now=at, summary=daily)
                return {"mode": mode, "summary": daily, "qualified": {}, "skipped": {}}

            judgement = _aware_utc(resolve_now())
            facts = None
            if recover:
                # Recovery needs the pre-expiry order set and uses the same
                # evidence as this round.  The network call stays outside the
                # ledger lock; audit/expiry/settlement take it afterwards.
                facts = loader(db, cycle_stock_codes(db), now=judgement)
                recover_paper_account(db, facts=facts, now=judgement)
            expired = expire_intraday_orders(db, now=judgement)
            codes = cycle_stock_codes(db)
            if facts is None:
                # Network I/O: no ledger lock is held here.
                facts = loader(db, codes, now=judgement)
            if not isinstance(facts, ExecutionFacts):
                raise TypeError("facts_loader must return ExecutionFacts")
            # Qualification and engine bookkeeping use the time after the
            # provider/recovery work returned.  The pre-fetch judgement would
            # make a slow fetch look like a quote from the future and reject a
            # legitimate snapshot as ``quote_age_out_of_bounds``.
            judgement = _aware_utc(facts_clock())
            if ledger_inconsistent(db):
                # Queries, cancellation and expiry remain available; no new
                # order may be matched against a ledger that does not replay.
                blocked = _with_expired(
                    MatchingCycleSummary(blockers=("ledger_inconsistent",)), expired
                )
                _record_engine_round(
                    db, mode=mode, now=judgement, summary=blocked, facts=facts
                )
                return {
                    "mode": mode,
                    "summary": blocked,
                    "qualified": {},
                    "skipped": {
                        str(key): int(value or 0)
                        for key, value in (read_engine_health(db).skipped or {}).items()
                    },
                }
            qualifications = _qualify_quotes(facts, judgement)
            cycle = matching_cycle or run_intraday_matching_cycle
            # Always pass a clock: a production caller may pass none, and the
            # judgement/freshness must be re-read under the lock rather than
            # frozen at the pre-lock value.
            summary = cycle(
                db,
                facts=facts,
                qualifications=qualifications,
                now=judgement,
                clock=facts_clock,
            )
            summary = _with_expired(summary, expired)
            _record_engine_round(
                db, mode=mode, now=judgement, summary=summary, facts=facts
            )
            return {
                "mode": mode,
                "summary": summary,
                "qualified": {
                    code: qualification.kind
                    for code, qualification in qualifications.items()
                },
                "skipped": {
                    str(key): int(value or 0)
                    for key, value in (read_engine_health(db).skipped or {}).items()
                },
            }
        except Exception as exc:
            _record_engine_round(
                db,
                mode=mode or _account_mode(db),
                now=_aware_utc(resolve_now()),
                error=exc,
            )
            raise
