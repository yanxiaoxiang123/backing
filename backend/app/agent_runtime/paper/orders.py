"""Shared preview, human authorization, activation and cancellation (Task 6).

Every public entry in this module owns the cross-process paper mutation lock
and exactly one transaction:

* ``preview_manual_order`` writes only an audit risk check and quote evidence;
  it never creates an order, freezes cash/shares, changes a risk setting or
  increments the account revision.
* ``confirm_manual_order`` re-checks the preview (actor, economic fingerprint,
  30 s expiry, account revision, settings version), re-evaluates current facts,
  then writes the order, the human authorization fact, the freeze and the
  events atomically.
* ``propose_intraday_order`` keeps the real Run, risk artifact and a pending
  ``ApprovalRecord``; a proposal never freezes cash or shares.
* ``decide_intraday_approval`` re-validates the artifact/facts/risk in the
  lock.  A failed approval stays pending; a proposal whose account-wide risk
  settings version changed is expired with ``risk_settings_changed`` so it
  cannot be approved on silently different assumptions.
* ``cancel_paper_order`` releases the freeze, revokes the authorization and
  synchronises the approval in the same transaction.  Repeated cancels are
  idempotent; a filled order conflicts.

The accounting primitives themselves (``reserve_order``/``release_reservation``)
never commit; this module composes them inside its transaction.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from typing import Any, Callable, Literal, TypeVar
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    ExecutionFacts,
    OrderIntent,
    RiskDecision,
    RiskSettingsSnapshot,
    economic_fingerprint,
    hard_accounting_blockers,
    is_soft_accounting_blocker,
)
from app.agent_runtime.paper.corporate_actions import corporate_action_blockers
from app.agent_runtime.paper.errors import (
    PaperCorporateActionUnresolved,
    PaperEvidenceUnavailable,
    PaperIdempotencyConflict,
    PaperLedgerBusy,
    PaperModeConflict,
    PaperOrderNotFound,
    PaperOrderNotExecutable,
    PaperPaused,
    PaperRiskSettingsChanged,
)
from app.agent_runtime.paper.ledger import (
    read_account_facts,
    release_reservation,
    reserve_order,
)
from app.agent_runtime.paper.locking import PaperLockBusy, paper_mutation_lock
from app.agent_runtime.paper.money import ZERO, money
from app.agent_runtime.paper.risk_settings import get_risk_settings
from app.config import settings as app_settings
from app.domain.paper import OrderView, PreviewView
from app.services.market_data import digest, naive_utc
from app.services.paper_intraday_risk import (
    evaluate_intraday_risk,
    validate_intraday_risk_artifact,
)
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderEvent,
    PaperQuoteEvidence,
    PaperRiskCheck,
)

DEFAULT_ACCOUNT_ID = "default"
SHANGHAI = ZoneInfo("Asia/Shanghai")
PREVIEW_TTL_SECONDS = 30
#: A confirmation/approval must not authorize facts collected much earlier.
FACTS_MAX_AGE_SECONDS = 10
MARKET_CLOSE = time(15, 0)
PREVIEW_STAGE = "preview"
PROPOSE_STAGE = "propose"
APPROVE_STAGE = "approve"
ACTIVATION_STAGE = "activation"
OP_CONFIRM = "confirm"
OP_PROPOSE = "propose"
ACTIVATION_EVENT = "opened"
_CANCELLABLE = ("open", "pending_approval", "approved")
_TERMINAL = ("filled", "expired", "rejected")

_T = TypeVar("_T")


class _RiskSettingsInvalidated(Exception):
    """Private signal: a stale proposal was marked invalid, do not commit yet."""

    def __init__(self, order_id: str) -> None:
        super().__init__(order_id)
        self.order_id = order_id

__all__ = [
    "FACTS_MAX_AGE_SECONDS",
    "PREVIEW_TTL_SECONDS",
    "cancel_paper_order",
    "confirm_manual_order",
    "decide_intraday_approval",
    "preview_manual_order",
    "propose_intraday_order",
]


# ---------------------------------------------------------------------------
# time / actor helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime, name: str = "now") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _actor(actor: str) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("an authenticated actor is required")
    value = actor.strip()
    if len(value) > 100:
        raise ValueError("actor is too long")
    return value


def _intent(intent: OrderIntent) -> OrderIntent:
    if not isinstance(intent, OrderIntent):
        raise TypeError("intent must be an OrderIntent")
    return intent


def _idempotency_key(key: str) -> str:
    if not isinstance(key, str) or not key.strip():
        raise ValueError("an idempotency key is required")
    value = key.strip()
    if len(value) > 128:
        raise ValueError("idempotency key is too long")
    return value


def _intraday_valid_until(now: datetime) -> datetime:
    """All intraday orders and unused authorizations expire at 15:00 Shanghai."""

    local = _aware_utc(now).astimezone(SHANGHAI)
    return datetime.combine(local.date(), MARKET_CLOSE, tzinfo=SHANGHAI).astimezone(
        timezone.utc
    )


def _aware_from_stored(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_aware(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# transaction / account helpers
# ---------------------------------------------------------------------------


@contextmanager
def _mutating(db: Session):
    """Acquire the account lock; map a non-blocking lock conflict to an error."""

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


def _ensure_run(db: Session, run_id: str) -> None:
    if not isinstance(run_id, str) or not run_id:
        raise ValueError("run_id is required for an agent proposal")
    if db.query(AgentRun.id).filter(AgentRun.run_id == run_id).first() is None:
        raise PaperOrderNotFound("agent run not found")


def _proposal_principal(actor: str, run_id: str) -> str:
    """Scope agent idempotency to its Run so two Runs cannot share an order."""

    scope = digest({"actor": actor, "run_id": run_id})[:12]
    return f"{actor[:40]}@{run_id[:40]}#{scope}"[:100]


def _ensure_facts_fresh(facts: ExecutionFacts, now: datetime) -> None:
    observed = facts.observed_at
    if observed is None:
        raise PaperEvidenceUnavailable("execution facts are missing an observation time")
    age = (_aware_utc(now) - _aware_utc(observed, "facts.observed_at")).total_seconds()
    if age < 0 or age > FACTS_MAX_AGE_SECONDS:
        raise PaperEvidenceUnavailable(
            "execution facts are stale or from the future; refresh quotes"
        )


def _corporate_blockers(db: Session, facts: ExecutionFacts) -> list[str]:
    """Hard trading gates only.

    An outstanding receivable or a pending bonus share is a representable
    asset: the intraday engine keeps settling it, so it is displayed in the
    summary/health/preview but must not freeze every new order.  Unresolved
    actions and missing coverage stay hard.
    """

    reasons: list[str] = []
    for code in sorted(facts.actions.missing):
        reasons.append(f"corporate_action_coverage_missing:{code}")
    for reason in facts.actions.unresolved_reasons:
        reasons.append(f"corporate_action_unresolved:{reason}")
    reasons.extend(
        hard_accounting_blockers(corporate_action_blockers(db))
    )
    return sorted(set(reasons))


def _soft_corporate_blockers(db: Session) -> list[str]:
    return sorted(
        {
            blocker
            for blocker in corporate_action_blockers(db)
            if is_soft_accounting_blocker(blocker)
        }
    )


def _ensure_trading_gates(
    db: Session, account: PaperAccount, facts: ExecutionFacts, now: datetime
) -> None:
    if bool(account.paused):
        raise PaperPaused()
    if account.execution_mode != "intraday_snapshot":
        raise PaperModeConflict(
            f"account execution mode is {account.execution_mode!r}, not intraday_snapshot"
        )
    revision = int(account.revision or 0)
    if int(facts.account_revision) != revision:
        raise PaperOrderNotExecutable(
            "stale_account_facts: account changed since the evidence was collected "
            f"(facts={facts.account_revision} account={revision})"
        )
    _ensure_facts_fresh(facts, now)
    blockers = _corporate_blockers(db, facts)
    if blockers:
        raise PaperCorporateActionUnresolved("; ".join(blockers))


def _gate_reasons(
    db: Session,
    account: PaperAccount,
    facts: ExecutionFacts,
    intent: OrderIntent,
    now: datetime,
    *,
    exclude_order_id: str | None = None,
) -> list[str]:
    """Diagnostic gates for a preview: report, never mutate or raise for state."""

    reasons: list[str] = []
    if bool(account.paused):
        reasons.append("paper_paused")
    if account.execution_mode != "intraday_snapshot":
        reasons.append("paper_mode_conflict")
    if int(facts.account_revision) != int(account.revision or 0):
        reasons.append("stale_account_facts")
    try:
        _ensure_facts_fresh(facts, now)
    except PaperEvidenceUnavailable:
        reasons.append("execution_facts_stale")
    reasons.extend(_corporate_blockers(db, facts))
    conflict = _open_order_conflict(
        db, intent.stock_code, exclude_order_id=exclude_order_id
    )
    if conflict is not None:
        reasons.append(f"open_order_conflict:{conflict.order_id}")
    return reasons


def _open_order_conflict(
    db: Session, stock_code: str, *, exclude_order_id: str | None = None
) -> PaperOrder | None:
    query = db.query(PaperOrder).filter(
        PaperOrder.execution_mode == "intraday_snapshot",
        PaperOrder.status == "open",
        PaperOrder.stock_code == stock_code,
    )
    if exclude_order_id is not None:
        query = query.filter(PaperOrder.order_id != exclude_order_id)
    return query.order_by(PaperOrder.activated_at.asc(), PaperOrder.id.asc()).first()


def _ensure_no_open_order(
    db: Session, stock_code: str, *, exclude_order_id: str | None = None
) -> None:
    conflict = _open_order_conflict(
        db, stock_code, exclude_order_id=exclude_order_id
    )
    if conflict is not None:
        raise PaperOrderNotExecutable(
            f"open_order_conflict:{conflict.order_id} already open for {stock_code}"
        )


def _evaluate(
    db: Session,
    intent: OrderIntent,
    facts: ExecutionFacts,
    now: datetime,
    *,
    exclude_order_id: str | None = None,
) -> tuple[RiskDecision, Any, RiskSettingsSnapshot]:
    account_facts = read_account_facts(db, now=_aware_utc(now))
    settings = get_risk_settings(db)
    decision = evaluate_intraday_risk(
        intent,
        account_facts,
        facts,
        settings,
        app_settings.PAPER_RISK_LIMITS,
        exclude_order_id=exclude_order_id,
    )
    return decision, account_facts, settings


def _order_intent(order: PaperOrder) -> OrderIntent:
    if order.limit_price is None:
        raise PaperOrderNotExecutable("intraday orders require a limit price")
    return OrderIntent(
        order.stock_code,
        order.side,
        int(order.quantity),
        money(order.limit_price),
    )


# ---------------------------------------------------------------------------
# audit evidence helpers
# ---------------------------------------------------------------------------


def _intent_payload(intent: OrderIntent) -> dict[str, Any]:
    return {
        "stock_code": intent.stock_code,
        "side": intent.side,
        "quantity": int(intent.quantity),
        "limit_price": format(intent.limit_price, "f"),
        "execution_mode": intent.execution_mode,
    }


def _fees_payload(fees: Any) -> dict[str, str] | None:
    if fees is None:
        return None
    return {
        "commission": format(fees.commission, "f"),
        "stamp_tax": format(fees.stamp_tax, "f"),
        "transfer_fee": format(fees.transfer_fee, "f"),
        "total": format(fees.total, "f"),
        "fee_version": fees.fee_version,
    }


def _decision_payload(decision: RiskDecision) -> dict[str, Any]:
    return {
        "allowed": bool(decision.allowed),
        "reason_code": decision.reason_code,
        "required_cash": format(decision.required_cash, "f"),
        "required_shares": int(decision.required_shares),
        "estimated_fees": _fees_payload(decision.estimated_fees),
        "stop_risk": format(decision.stop_risk, "f"),
        "engine_version": decision.engine_version,
        "policy_version": decision.policy_version,
        "settings_version": int(decision.settings_version),
        "account_revision": int(decision.account_revision),
        "input_fingerprint": decision.input_fingerprint,
    }


def _persist_quote(
    db: Session, facts: ExecutionFacts, stock_code: str
) -> PaperQuoteEvidence | None:
    quote = facts.quotes.get(stock_code)
    if quote is None:
        return None
    existing = (
        db.query(PaperQuoteEvidence)
        .filter(PaperQuoteEvidence.fingerprint == quote.fingerprint)
        .one_or_none()
    )
    if existing is not None:
        return existing
    row = PaperQuoteEvidence(
        evidence_id=f"qe-{uuid4().hex[:24]}",
        stock_code=quote.stock_code,
        last_price=money(quote.last_price),
        previous_close=money(quote.previous_close),
        volume_shares=int(quote.volume_shares),
        market_at=naive_utc(_aware_utc(quote.market_at, "quote.market_at")),
        received_at=naive_utc(_aware_utc(quote.received_at, "quote.received_at")),
        source_id=quote.source_id,
        vendor=quote.vendor,
        fingerprint=quote.fingerprint,
        status=quote.status,
        cache_age_ms=quote.cache_age_ms,
        stale=bool(quote.stale),
        payload_json=dict(quote.raw_payload) if quote.raw_payload else None,
    )
    db.add(row)
    db.flush()
    return row


def _rules_version(facts: ExecutionFacts, stock_code: str) -> str:
    rule = facts.rules.get(stock_code)
    if (
        rule is None
        or not rule.calendar_evidence_version
        or not rule.security_status_version
    ):
        return "rules_unavailable"
    return (
        f"{rule.calendar_evidence_version}|{rule.security_status_version}"
    )[:40]


def _write_risk_check(
    db: Session,
    *,
    stage: str,
    intent: OrderIntent,
    decision: RiskDecision,
    facts: ExecutionFacts,
    account: Any,
    settings: RiskSettingsSnapshot,
    actor: str,
    allowed: bool,
    reason_code: str,
    order_id: str | None = None,
    run_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> tuple[PaperRiskCheck, PaperQuoteEvidence | None]:
    quote = _persist_quote(db, facts, intent.stock_code)
    observed = facts.observed_at
    payload: dict[str, Any] = {
        "stage": stage,
        "actor": actor,
        "economic_fingerprint": economic_fingerprint(intent),
        "intent": _intent_payload(intent),
        "account_revision": int(account.revision or 0),
        "settings_version": int(settings.version),
        "settings_stops": {
            code: format(value, "f") for code, value in sorted(settings.stops.items())
        },
        "observed_at": (
            _aware_utc(observed).isoformat() if observed is not None else None
        ),
        "quote_evidence_id": quote.id if quote is not None else None,
        "quote_fingerprint": quote.fingerprint if quote is not None else None,
        "decision": _decision_payload(decision),
    }
    payload.update(extra or {})
    row = PaperRiskCheck(
        check_id=f"pc-{uuid4().hex[:24]}",
        account_id=account.account_id,
        order_id=order_id,
        run_id=run_id,
        stage=stage,
        allowed=bool(allowed),
        # Stable reason codes are column-bounded; blockers keep full text in
        # input_json, where an audit can read the untruncated evidence.
        reason_code=(reason_code or "")[:64] or None,
        input_json=payload,
        input_fingerprint=decision.input_fingerprint,
        account_revision=int(account.revision or 0),
        rules_version=_rules_version(facts, intent.stock_code),
        engine_version=decision.engine_version,
        policy_version=decision.policy_version,
        settings_version=int(settings.version),
        checksum=digest(payload),
    )
    db.add(row)
    db.flush()
    return row, quote


def _next_event_seq(db: Session, order_id: str) -> int:
    db.flush()
    highest = (
        db.query(func.max(PaperOrderEvent.seq))
        .filter(PaperOrderEvent.order_id == order_id)
        .scalar()
        or 0
    )
    return int(highest) + 1


def _append_event(
    db: Session,
    order: PaperOrder,
    event_type: str,
    detail: dict[str, Any] | None = None,
) -> PaperOrderEvent:
    row = PaperOrderEvent(
        order_id=order.order_id,
        seq=_next_event_seq(db, order.order_id),
        event_type=event_type,
        detail_json=detail,
    )
    db.add(row)
    db.flush()
    return row


def _write_opened_event(
    db: Session,
    order: PaperOrder,
    *,
    authorization: PaperOrderAuthorization,
    actor: str,
    now: datetime,
    preview_id: str | None = None,
) -> None:
    """Last activation write; tests inject a failure here to prove rollback."""

    _append_event(
        db,
        order,
        ACTIVATION_EVENT,
        {
            "actor": actor,
            "authorization_id": authorization.id,
            "preview_id": preview_id,
            "activated_at": _aware_utc(now).isoformat(),
        },
    )


# ---------------------------------------------------------------------------
# views
# ---------------------------------------------------------------------------


def _order_view(
    db: Session,
    order: PaperOrder,
    *,
    authorization: PaperOrderAuthorization | None = None,
    risk_check: PaperRiskCheck | None = None,
    quote_id: int | None = None,
) -> OrderView:
    if authorization is None:
        authorization = (
            db.query(PaperOrderAuthorization)
            .filter(PaperOrderAuthorization.order_id == order.order_id)
            .one_or_none()
        )
    if risk_check is None:
        risk_check = (
            db.query(PaperRiskCheck)
            .filter(PaperRiskCheck.order_id == order.order_id)
            .order_by(PaperRiskCheck.id.desc())
            .first()
        )
    if quote_id is None and risk_check is not None and risk_check.input_json:
        value = risk_check.input_json.get("quote_evidence_id")
        quote_id = int(value) if value is not None else None
    fingerprint = order.request_fingerprint
    if fingerprint is None and authorization is not None:
        fingerprint = authorization.params_fingerprint
    return OrderView(
        order_id=order.order_id,
        source=order.source,
        execution_mode=order.execution_mode,
        status=order.status,
        stock_code=order.stock_code,
        side=order.side,
        quantity=int(order.quantity),
        limit_price=order.limit_price,
        valid_until=_aware_from_stored(order.expires_at),
        economic_fingerprint=fingerprint,
        authorization_id=authorization.id if authorization is not None else None,
        risk_check_id=risk_check.id if risk_check is not None else None,
        quote_evidence_id=quote_id,
    )


def _preview_risk_payload(
    intent: OrderIntent,
    decision: RiskDecision,
    account: Any,
    settings: RiskSettingsSnapshot,
    facts: ExecutionFacts,
    reasons: list[str],
    *,
    soft_blockers: list[str] | None = None,
) -> dict[str, Any]:
    code = intent.stock_code
    holding = account.listed_positions.get(code)
    listed = int(holding.listed_quantity) if holding is not None else 0
    pending = (
        int(holding.pending_quantity)
        if holding is not None
        else int(account.pending_positions.get(code, 0))
    )
    bought_today = int(account.bought_today.get(code, 0))
    frozen_shares = sum(
        shares
        for held_code, shares in account.active_share_reservations.values()
        if held_code == code
    )
    reserved_cash = money(sum(account.active_reservations.values(), ZERO))
    quote = facts.quotes.get(code)
    return {
        "allowed": bool(decision.allowed and not reasons),
        "reason_code": reasons[0] if reasons else decision.reason_code,
        "gates": list(reasons),
        # Display-only: these assets do not block new orders.
        "soft_blockers": list(soft_blockers or []),
        "economic_fingerprint": economic_fingerprint(intent),
        "required_cash": format(decision.required_cash, "f"),
        "required_shares": int(decision.required_shares),
        "estimated_fees": _fees_payload(decision.estimated_fees),
        "stop_risk": format(decision.stop_risk, "f"),
        "engine_version": decision.engine_version,
        "policy_version": decision.policy_version,
        "settings_version": int(settings.version),
        "cash": format(account.cash, "f"),
        "reserved_cash": format(reserved_cash, "f"),
        "available_cash": format(money(account.cash - reserved_cash), "f"),
        "position": {"listed": listed, "pending": pending, "economic": listed + pending},
        "sellable_shares": max(0, listed - bought_today - frozen_shares),
        "quote": (
            {
                "source_id": quote.source_id,
                "vendor": quote.vendor,
                "last_price": format(quote.last_price, "f"),
                "market_at": _aware_utc(quote.market_at).isoformat(),
                "received_at": _aware_utc(quote.received_at).isoformat(),
                "fingerprint": quote.fingerprint,
                "stale": bool(quote.stale),
            }
            if quote is not None
            else None
        ),
    }


# ---------------------------------------------------------------------------
# idempotency / preview lookup
# ---------------------------------------------------------------------------


def _idempotent_order(
    db: Session, principal: str, operation: str, key: str, fingerprint: str
) -> PaperOrder | None:
    existing = (
        db.query(PaperOrder)
        .filter(
            PaperOrder.idempotency_principal == principal,
            PaperOrder.idempotency_operation == operation,
            PaperOrder.idempotency_key == key,
        )
        .one_or_none()
    )
    if existing is None:
        return None
    if existing.request_fingerprint != fingerprint:
        raise PaperIdempotencyConflict(
            "idempotency key was already used for different economic parameters"
        )
    return existing


def _load_preview(db: Session, preview_id: str) -> PaperRiskCheck:
    if not isinstance(preview_id, str) or not preview_id:
        raise PaperOrderNotExecutable("preview_not_found: missing preview id")
    check = (
        db.query(PaperRiskCheck)
        .filter(PaperRiskCheck.check_id == preview_id)
        .one_or_none()
    )
    if check is None or check.stage != PREVIEW_STAGE:
        raise PaperOrderNotFound("preview_not_found")
    return check


def _mark_preview_consumed(check: PaperRiskCheck, now: datetime) -> None:
    payload = dict(check.input_json or {})
    payload["consumed_at"] = _aware_utc(now).isoformat()
    check.input_json = payload


# ---------------------------------------------------------------------------
# public entries
# ---------------------------------------------------------------------------


def preview_manual_order(
    db: Session,
    intent: OrderIntent,
    *,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> PreviewView:
    """Return fees, balances, quote provenance and risk without side effects."""

    intent = _intent(intent)
    actor = _actor(actor)
    now = _aware_utc(now)
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")

    def action() -> PreviewView:
        account = _load_account(db)
        reasons = _gate_reasons(db, account, facts, intent, now)
        soft_blockers = _soft_corporate_blockers(db)
        decision, account_facts, settings = _evaluate(
            db, intent, facts, now
        )
        expires_at = now + timedelta(seconds=PREVIEW_TTL_SECONDS)
        check, _quote = _write_risk_check(
            db,
            stage=PREVIEW_STAGE,
            intent=intent,
            decision=decision,
            facts=facts,
            account=account_facts,
            settings=settings,
            actor=actor,
            allowed=decision.allowed and not reasons,
            reason_code=reasons[0] if reasons else decision.reason_code,
            extra={
                "preview_id": True,
                "expires_at": expires_at.isoformat(),
                "consumed_at": None,
                "gates": list(reasons),
            },
        )
        return PreviewView(
            preview_id=check.check_id,
            expires_at=expires_at,
            economic_fingerprint=economic_fingerprint(intent),
            account_revision=int(account_facts.revision),
            risk_settings_version=int(settings.version),
            risk=_preview_risk_payload(
                intent,
                decision,
                account_facts,
                settings,
                facts,
                reasons,
                soft_blockers=soft_blockers,
            ),
        )

    return _run(db, action)


def confirm_manual_order(
    db: Session,
    intent: OrderIntent,
    *,
    preview_id: str,
    idempotency_key: str,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    """Human authorization: re-check, then order + authorization + freeze."""

    intent = _intent(intent)
    actor = _actor(actor)
    key = _idempotency_key(idempotency_key)
    now = _aware_utc(now)
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")

    def action() -> OrderView:
        return _confirm_locked(
            db, intent, preview_id=preview_id, key=key, actor=actor, facts=facts, now=now
        )

    return _run(db, action)


def _confirm_locked(
    db: Session,
    intent: OrderIntent,
    *,
    preview_id: str,
    key: str,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    fingerprint = economic_fingerprint(intent)
    existing = _idempotent_order(db, actor, OP_CONFIRM, key, fingerprint)
    if existing is not None:
        return _order_view(db, existing)

    account = _load_account(db)
    settings = get_risk_settings(db)
    check = _load_preview(db, preview_id)
    payload = dict(check.input_json or {})
    if payload.get("actor") != actor:
        raise PaperOrderNotExecutable("preview_actor_mismatch")
    if payload.get("economic_fingerprint") != fingerprint:
        raise PaperOrderNotExecutable("preview_intent_mismatch")
    if payload.get("consumed_at"):
        raise PaperOrderNotExecutable("preview_used: create a new preview")
    expires_at = _parse_aware(payload.get("expires_at"))
    if expires_at is None or now >= expires_at:
        raise PaperOrderNotExecutable("preview_expired: create a new preview")
    if payload.get("settings_version") != settings.version:
        raise PaperRiskSettingsChanged(
            "preview was bound to an older risk settings version"
        )
    if payload.get("account_revision") != int(account.revision or 0):
        raise PaperOrderNotExecutable(
            "preview_stale: account changed since the preview"
        )
    if not check.allowed:
        raise PaperOrderNotExecutable(f"preview_rejected:{check.reason_code}")

    _ensure_trading_gates(db, account, facts, now)
    decision, account_facts, settings = _evaluate(db, intent, facts, now)
    if not decision.allowed:
        raise PaperOrderNotExecutable(f"risk_blocked:{decision.reason_code}")
    _ensure_no_open_order(db, intent.stock_code)

    valid_until = _intraday_valid_until(now)
    order = PaperOrder(
        order_id=f"mo-{uuid4().hex[:24]}",
        run_id=None,
        approval_id=None,
        risk_artifact_id=None,
        stock_code=intent.stock_code,
        side=intent.side,
        quantity=intent.quantity,
        limit_price=intent.limit_price,
        status="open",
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        activated_at=naive_utc(now),
        expires_at=naive_utc(valid_until),
        trade_date=_aware_utc(now).astimezone(SHANGHAI).date().isoformat(),
        idempotency_principal=actor,
        idempotency_operation=OP_CONFIRM,
        idempotency_key=key,
        request_fingerprint=fingerprint,
    )
    db.add(order)
    db.flush()

    authorization = PaperOrderAuthorization(
        order_id=order.order_id,
        authenticated_by=actor,
        authorized_at=naive_utc(now),
        params_fingerprint=fingerprint,
        source="manual",
        approval_id=None,
        expires_at=naive_utc(valid_until),
        status="active",
        evidence_json={
            "preview_id": preview_id,
            "risk_check_id": check.id,
            "economic_fingerprint": fingerprint,
        },
    )
    db.add(authorization)
    db.flush()

    reserve_order(db, order, now=now)
    check_row, quote_row = _write_risk_check(
        db,
        stage=ACTIVATION_STAGE,
        intent=intent,
        decision=decision,
        facts=facts,
        account=account_facts,
        settings=settings,
        actor=actor,
        allowed=True,
        reason_code=decision.reason_code,
        order_id=order.order_id,
        extra={"preview_id": preview_id, "authorization_id": authorization.id},
    )
    _write_opened_event(
        db,
        order,
        authorization=authorization,
        actor=actor,
        now=now,
        preview_id=preview_id,
    )
    _mark_preview_consumed(check, now)
    return _order_view(
        db,
        order,
        authorization=authorization,
        risk_check=check_row,
        quote_id=quote_row.id if quote_row is not None else None,
    )


def propose_intraday_order(
    db: Session,
    intent: OrderIntent,
    *,
    run_id: str,
    risk_artifact_id: int,
    idempotency_key: str,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    """Agent proposal: real Run + risk artifact + pending approval, no freeze."""

    intent = _intent(intent)
    actor = _actor(actor)
    key = _idempotency_key(idempotency_key)
    now = _aware_utc(now)
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")
    if not isinstance(risk_artifact_id, int) or isinstance(risk_artifact_id, bool):
        raise ValueError("risk_artifact_id must be an integer")

    def action() -> OrderView:
        return _propose_locked(
            db,
            intent,
            run_id=run_id,
            risk_artifact_id=risk_artifact_id,
            key=key,
            actor=actor,
            facts=facts,
            now=now,
        )

    return _run(db, action)


def _propose_locked(
    db: Session,
    intent: OrderIntent,
    *,
    run_id: str,
    risk_artifact_id: int,
    key: str,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    fingerprint = economic_fingerprint(intent)
    principal = _proposal_principal(actor, run_id)
    existing = _idempotent_order(db, principal, OP_PROPOSE, key, fingerprint)
    if existing is not None:
        return _order_view(db, existing)

    _ensure_run(db, run_id)
    account = _load_account(db)
    # Artifact/settings validation precedes the account gates so a proposal on
    # an older risk settings version always reports ``risk_settings_changed``.
    saved = validate_intraday_risk_artifact(
        db,
        run_id=run_id,
        risk_artifact_id=risk_artifact_id,
        intent=intent,
        now=now,
    )
    _ensure_trading_gates(db, account, facts, now)
    decision, account_facts, settings = _evaluate(db, intent, facts, now)
    if not decision.allowed:
        raise PaperOrderNotExecutable(f"risk_blocked:{decision.reason_code}")

    valid_until = _intraday_valid_until(now)
    order = PaperOrder(
        order_id=f"po-{uuid4().hex[:24]}",
        run_id=run_id,
        approval_id=None,
        risk_artifact_id=risk_artifact_id,
        stock_code=intent.stock_code,
        side=intent.side,
        quantity=intent.quantity,
        limit_price=intent.limit_price,
        status="pending_approval",
        source="agent",
        execution_mode="intraday_snapshot",
        order_type="limit",
        activated_at=None,
        expires_at=naive_utc(valid_until),
        trade_date=None,
        idempotency_principal=principal,
        idempotency_operation=OP_PROPOSE,
        idempotency_key=key,
        request_fingerprint=fingerprint,
    )
    db.add(order)
    db.flush()

    approval = ApprovalRecord(
        run_id=run_id,
        action="paper.order",
        summary=(
            f"{intent.side} {intent.quantity} 股 {intent.stock_code} "
            f"限价 {format(intent.limit_price, 'f')}"
        ),
        direction=intent.side,
        target_position_pct=None,
        risk_summary=(
            "盘中快照限价单：批准时重新校验行情与风险，通过后才授权、冻结并报单"
        ),
        expires_at=naive_utc(valid_until),
        status="pending",
    )
    db.add(approval)
    db.flush()
    order.approval_id = approval.id

    check_row, quote_row = _write_risk_check(
        db,
        stage=PROPOSE_STAGE,
        intent=intent,
        decision=decision,
        facts=facts,
        account=account_facts,
        settings=settings,
        actor=actor,
        allowed=True,
        reason_code=decision.reason_code,
        order_id=order.order_id,
        run_id=run_id,
        extra={
            "approval_id": approval.id,
            "risk_artifact_id": risk_artifact_id,
            "artifact_orders": len(saved.get("orders") or []),
        },
    )
    _append_event(
        db,
        order,
        "proposed",
        {
            "actor": actor,
            "approval_id": approval.id,
            "risk_artifact_id": risk_artifact_id,
            "risk_check_id": check_row.id,
            "economic_fingerprint": fingerprint,
        },
    )
    return _order_view(
        db,
        order,
        risk_check=check_row,
        quote_id=quote_row.id if quote_row is not None else None,
    )


def decide_intraday_approval(
    db: Session,
    approval_id: int,
    decision: Literal["approved", "rejected"],
    *,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    """Approve/reject one pending agent proposal inside the account lock."""

    actor = _actor(actor)
    now = _aware_utc(now)
    if decision not in ("approved", "rejected"):
        raise ValueError(f"unsupported decision: {decision!r}")
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")

    def action() -> OrderView | _RiskSettingsInvalidated:
        try:
            return _decide_locked(
                db, approval_id, decision, actor=actor, facts=facts, now=now
            )
        except _RiskSettingsInvalidated as invalidated:
            # The invalidation marks are part of this entry's single
            # transaction; ``_run`` commits them exactly once below.
            return invalidated

    outcome = _run(db, action)
    if isinstance(outcome, _RiskSettingsInvalidated):
        raise PaperRiskSettingsChanged(
            "risk settings changed; proposal "
            f"{outcome.order_id} was invalidated and must be re-proposed"
        )
    return outcome


def _ensure_never_activated(db: Session, order: PaperOrder) -> None:
    if (
        db.query(PaperFill.id)
        .filter(PaperFill.order_id == order.order_id)
        .first()
        is not None
    ):
        raise PaperOrderNotExecutable(
            f"order_state:{order.order_id} already has a fill"
        )
    if (
        db.query(PaperOrderAuthorization.id)
        .filter(PaperOrderAuthorization.order_id == order.order_id)
        .first()
        is not None
    ):
        raise PaperOrderNotExecutable(
            "approval_already_used: the order already has an authorization fact"
        )


def _invalidate_proposal(
    db: Session,
    order: PaperOrder,
    approval: ApprovalRecord,
    *,
    actor: str,
    now: datetime,
) -> None:
    """Mark a stale pending proposal without rewriting its risk evidence."""

    order.status = "expired"
    order.trigger_note = "risk_settings_changed"
    approval.status = "expired"
    approval.decided_by = actor
    approval.decided_at = naive_utc(now)
    note = "风险设置已变化，需重新评估并提交新提议"
    approval.risk_summary = f"{approval.risk_summary}；{note}" if approval.risk_summary else note
    _append_event(
        db,
        order,
        "expired",
        {
            "reason": "risk_settings_changed",
            "actor": actor,
            "previous_artifact": order.risk_artifact_id,
        },
    )


def _decide_locked(
    db: Session,
    approval_id: int,
    decision: str,
    *,
    actor: str,
    facts: ExecutionFacts,
    now: datetime,
) -> OrderView:
    approval = db.get(ApprovalRecord, approval_id)
    if approval is None:
        raise PaperOrderNotFound("approval_not_found")
    order = (
        db.query(PaperOrder)
        .filter(PaperOrder.approval_id == approval.id)
        .one_or_none()
    )
    if order is None:
        raise PaperOrderNotFound("approval_not_found: no order for approval")
    if approval.run_id != order.run_id:
        raise PaperOrderNotFound(
            "approval_run_mismatch: approval and order belong to different runs"
        )
    if order.execution_mode != "intraday_snapshot":
        raise PaperModeConflict("approval is for a daily_open order")
    if order.source != "agent" or not order.run_id:
        raise PaperOrderNotFound("approval_not_found: not an agent order")
    _ensure_never_activated(db, order)
    if approval.status != "pending":
        raise PaperOrderNotExecutable(f"approval_state:{approval.status}")
    if order.status != "pending_approval":
        raise PaperOrderNotExecutable(f"order_state:{order.status}")

    if decision == "rejected":
        approval.status = "rejected"
        approval.decided_by = actor
        approval.decided_at = naive_utc(now)
        order.status = "rejected"
        _append_event(
            db, order, "rejected", {"actor": actor, "reason": "human_rejected"}
        )
        return _order_view(db, order)

    account = _load_account(db)
    intent = _order_intent(order)
    if order.risk_artifact_id is None:
        raise PaperOrderNotExecutable("approval is missing its risk artifact")
    try:
        validate_intraday_risk_artifact(
            db,
            run_id=order.run_id,
            risk_artifact_id=int(order.risk_artifact_id),
            intent=intent,
            now=now,
            # The proposal is valid for the trading day.  Approval below
            # re-evaluates current facts/risk; only the artifact's identity,
            # hash, engine, settings version and exact intent are re-checked.
            enforce_age=False,
        )
    except PaperRiskSettingsChanged:
        # Internal helpers never commit.  Signal the public entry so the
        # invalidation is committed exactly once, by its own transaction
        # boundary, before ``PaperRiskSettingsChanged`` is raised.
        _invalidate_proposal(db, order, approval, actor=actor, now=now)
        raise _RiskSettingsInvalidated(order.order_id) from None
    _ensure_trading_gates(db, account, facts, now)

    risk, account_facts, settings = _evaluate(
        db, intent, facts, now, exclude_order_id=order.order_id
    )
    if not risk.allowed:
        raise PaperOrderNotExecutable(f"risk_blocked:{risk.reason_code}")
    _ensure_no_open_order(
        db, order.stock_code, exclude_order_id=order.order_id
    )

    valid_until = _intraday_valid_until(now)
    order.status = "open"
    order.activated_at = naive_utc(now)
    order.expires_at = naive_utc(valid_until)
    order.trade_date = _aware_utc(now).astimezone(SHANGHAI).date().isoformat()
    approval.status = "approved"
    approval.decided_by = actor
    approval.decided_at = naive_utc(now)
    approval.expires_at = naive_utc(valid_until)
    db.flush()

    authorization = PaperOrderAuthorization(
        order_id=order.order_id,
        authenticated_by=actor,
        authorized_at=naive_utc(now),
        params_fingerprint=economic_fingerprint(intent),
        source="agent",
        approval_id=approval.id,
        expires_at=naive_utc(valid_until),
        status="active",
        evidence_json={
            "approval_id": approval.id,
            "risk_artifact_id": order.risk_artifact_id,
            "economic_fingerprint": economic_fingerprint(intent),
        },
    )
    db.add(authorization)
    db.flush()

    reserve_order(db, order, now=now)
    _append_event(
        db,
        order,
        "approved",
        {
            "actor": actor,
            "approval_id": approval.id,
            "risk_artifact_id": order.risk_artifact_id,
        },
    )
    check_row, quote_row = _write_risk_check(
        db,
        stage=APPROVE_STAGE,
        intent=intent,
        decision=risk,
        facts=facts,
        account=account_facts,
        settings=settings,
        actor=actor,
        allowed=True,
        reason_code=risk.reason_code,
        order_id=order.order_id,
        run_id=order.run_id,
        extra={
            "approval_id": approval.id,
            "authorization_id": authorization.id,
        },
    )
    _write_opened_event(
        db, order, authorization=authorization, actor=actor, now=now
    )
    return _order_view(
        db,
        order,
        authorization=authorization,
        risk_check=check_row,
        quote_id=quote_row.id if quote_row is not None else None,
    )


def cancel_paper_order(
    db: Session,
    order_id: str,
    *,
    actor: str,
    run_id: str | None,
    now: datetime,
) -> OrderView:
    """Cancel a cancellable order; repeated cancels return the same view."""

    actor = _actor(actor)
    now = _aware_utc(now)
    if not isinstance(order_id, str) or not order_id:
        raise ValueError("order_id is required")

    def action() -> OrderView:
        return _cancel_locked(
            db, order_id, actor=actor, run_id=run_id, now=now
        )

    return _run(db, action)


def _cancel_locked(
    db: Session,
    order_id: str,
    *,
    actor: str,
    run_id: str | None,
    now: datetime,
) -> OrderView:
    order = (
        db.query(PaperOrder).filter(PaperOrder.order_id == order_id).one_or_none()
    )
    if order is None:
        raise PaperOrderNotFound("order_not_found")
    if run_id is not None:
        if order.source != "agent" or order.run_id != run_id:
            raise PaperOrderNotFound(
                "order_not_owned_by_run: an agent may only cancel its own run's order"
            )
    if order.status == "cancelled":
        return _order_view(db, order)
    if order.status in _TERMINAL:
        raise PaperOrderNotExecutable(f"order_state:{order.status}")
    if order.status not in _CANCELLABLE:
        raise PaperOrderNotExecutable(f"order_state:{order.status}")

    order.status = "cancelled"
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
            # Only a still-undecided card records who cancelled it; an
            # approved card keeps the human authorizer in the audit trail.
            approval.decided_by = actor
            approval.decided_at = naive_utc(now)
        approval.status = "expired"
    if order.execution_mode == "intraday_snapshot":
        release_reservation(db, order, reason="cancelled", now=now)
    _append_event(
        db,
        order,
        "cancelled",
        {
            "actor": actor,
            "reason": "cancelled_by_user" if run_id is None else "cancelled_by_agent",
        },
    )
    return _order_view(db, order, authorization=authorization)
