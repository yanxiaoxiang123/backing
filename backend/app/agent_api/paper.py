"""模拟盘 API（规格 v2 决策 21-23；US-3.1/3.2/3.5）。

- POST /agent-runs/{run_id}/approvals/{approval_id}/decide  审批决策（联动订单）
- GET  /agent-runs/{run_id}/approvals                       审批列表（工作台审批卡）
- POST /paper/match                                         手动触发撮合循环（demo/验收）
- GET  /paper/account | /paper/orders                       账户状态与订单（只读）
- GET  /paper/events                                        订单/资金事件（重放审计）

认证：沿用现有 session cookie / X-API-Key（get_current_api_key）。
"""

import logging
from datetime import date, datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from app.agent_runtime.paper import control as paper_control
from app.agent_runtime.paper import queries as paper_queries
from app.agent_runtime.paper import service as paper_service
from app.agent_runtime.paper.contracts import ExecutionFacts
from app.agent_runtime.paper.errors import (
    PaperEvidenceUnavailable,
    PaperOrderNotFound,
    PaperOrderNotExecutable,
)
from app.agent_runtime.paper.risk_settings import (
    get_risk_settings,
    save_risk_setting,
)
from app.auth import get_current_api_key, get_authenticated_actor
from app.config import get_db
from app.domain.paper import (
    ConfirmOrderRequest,
    ExecutionMode,
    IntradayRunRiskRequest,
    OrderIntentRequest,
    OrderSource,
    PaperBuyQuote,
    PaperRecordFilters,
    RiskSettingsView,
    SaveRiskSettingRequest,
)
from app.domain.risk import PortfolioRiskRequest
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.paper_trading import (
    PaperCashEvent,
    PaperOrder,
    PaperOrderEvent,
    PaperPosition,
    PaperRiskCheck,
)
from app.tools.base import ToolContext
from app.tools.execution import ProposeOrderParams, _propose_order

logger = logging.getLogger(__name__)

router = APIRouter()

#: Evidence failures are retryable state, not authorization conflicts.
_QUOTE_ERROR_CODES = {
    "quote_missing": "quote_unavailable",
    "quote_not_fresh": "quote_stale",
    "quote_stock_mismatch": "quote_unavailable",
    "quote_outside_trading_session": "quote_unavailable",
    "quote_market_date_mismatch": "quote_unavailable",
    "quote_market_time_invalid": "quote_unavailable",
    "quote_age_out_of_bounds": "quote_stale",
    "execution_facts_stale": "quote_stale",
    "evidence_time_missing": "quote_stale",
    "evidence_time_invalid": "quote_stale",
}
_RULES_ERROR_CODES = {
    "rules_missing": "rules_unavailable",
    "rules_unverified": "rules_unavailable",
    "rules_stock_mismatch": "rules_unavailable",
    "rules_trade_date_mismatch": "calendar_unknown",
    "participation_evidence_missing": "rules_unavailable",
}


def _now_utc() -> datetime:
    """Settable clock for deterministic API tests; always aware UTC."""

    return datetime.now(timezone.utc)


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _risk_settings_payload(snapshot: Any) -> dict[str, Any]:
    return {
        "version": int(snapshot.version),
        "stops": {
            code: format(value, "f")
            for code, value in sorted(snapshot.stops.items())
        },
    }


def _record_filters(
    *,
    source: OrderSource | None,
    mode: ExecutionMode | None,
    status: str | None,
    date_from: date | None,
    date_to: date | None,
    order_id: str | None,
    stock_code: str | None = None,
) -> PaperRecordFilters:
    try:
        return PaperRecordFilters(
            source=source,
            mode=mode,
            status=status,
            date_from=date_from,
            date_to=date_to,
            order_id=order_id,
            stock_code=stock_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _record_page(
    db: Session,
    kind: str,
    *,
    filters: PaperRecordFilters,
    cursor: str | None,
    limit: int | None,
    resource_key: str,
) -> dict[str, Any]:
    try:
        page = paper_queries.list_paper_records(
            db,
            kind,  # type: ignore[arg-type]
            filters=filters,
            cursor=cursor,
            limit=limit if limit is not None else filters.limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    payload = page.model_dump(mode="json")
    body: dict[str, Any] = {
        resource_key: payload[resource_key],
        "next_cursor": payload["next_cursor"],
    }
    if kind == "fills":
        body["meta"] = {
            "matching_model": paper_queries.MATCHING_MODEL,
            "tax_disclosure": paper_queries.TAX_DISCLOSURE,
        }
    return body


def _translate_order_error(exc: PaperOrderNotExecutable) -> Exception:
    """Map internal state/evidence reasons onto the stable API contract."""

    if isinstance(exc, PaperOrderNotFound):
        return exc
    text = str(exc.detail)
    head, _, tail = text.partition(":")
    reason = (
        tail.split(":", 1)[0]
        if head in {"risk_blocked", "preview_rejected"} and tail
        else head
    )
    if reason in _QUOTE_ERROR_CODES:
        return PaperEvidenceUnavailable(
            text, error_code=_QUOTE_ERROR_CODES[reason]
        )
    if reason in _RULES_ERROR_CODES:
        return PaperEvidenceUnavailable(
            text, error_code=_RULES_ERROR_CODES[reason]
        )
    if head in {"order_state", "approval_state"}:
        return PaperOrderNotExecutable(text, error_code="order_state_conflict")
    # Stable, specific 409 codes for state/evidence conflicts that used to
    # degrade to the generic ``paper_order_not_executable``.
    if head in {
        "open_order_conflict",
        "approval_already_used",
        "stale_account_facts",
    }:
        return PaperOrderNotExecutable(text, error_code=head)
    if head in {"preview_expired", "preview_used"}:
        return PaperOrderNotExecutable(text, error_code="preview_expired")
    if head in {
        "preview_stale",
        "preview_actor_mismatch",
        "preview_intent_mismatch",
    }:
        return PaperOrderNotExecutable(text, error_code="preview_stale")
    if head in {"risk_blocked", "preview_rejected"}:
        return PaperOrderNotExecutable(text, error_code=(reason or head)[:64])
    return exc


class DecideRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    # 兼容旧客户端字段；服务端始终使用认证主体，绝不信任客户端声明。
    decided_by: str | None = None


class ExecutionModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_mode: Literal["daily_open", "intraday_snapshot"]
    #: First intraday enablement only: acknowledge that company actions with a
    #: record date before the new ledger start will not be credited.
    acknowledge_historical_company_actions: bool = False


class TradingStateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool


def _control_facts(
    db: Session, *, now: datetime, clock: Any | None = None
) -> ExecutionFacts:
    """Evidence for mode checks; collect codes first, network stays outside."""

    codes = {
        position.stock_code
        for position in db.query(PaperPosition).all()
        if int(position.quantity or 0) > 0 or int(position.pending_quantity or 0) > 0
    }
    codes |= {
        order.stock_code
        for order in db.query(PaperOrder)
        .filter(
            PaperOrder.status.in_(("pending_approval", "approved", "open")),
        )
        .all()
    }
    if codes:
        return paper_service.execution_facts(db, codes, now=now, clock=clock)
    from app.agent_runtime.paper.ledger import read_account_facts

    account = read_account_facts(db, now=now)
    return ExecutionFacts(account_revision=account.revision, observed_at=now)


@router.post("/agent-runs/{run_id}/paper-orders", status_code=201)
def propose_run_order(
    run_id: str, body: ProposeOrderParams, db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    if db.query(AgentRun.id).filter_by(run_id=run_id).first() is None:
        raise HTTPException(status_code=404, detail="研究运行不存在")
    from app.domain.stock_codes import normalize_stock_code

    try:
        body.stock_code = normalize_stock_code(body.stock_code)
        return _propose_order(body, ToolContext(db=db, run_id=run_id, actor=actor,
                                                granted_permissions={"read", "approval"}))
    except ValueError as exc:
        # Intraday proposals are new API surface: a malformed request is a
        # request-validation failure (422).  The legacy daily path keeps its
        # historical 400 semantics unchanged.
        status_code = (
            422 if body.execution_mode == "intraday_snapshot" else 400
        )
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc
    except PaperOrderNotExecutable as exc:
        raise _translate_order_error(exc) from None


@router.post("/agent-runs/{run_id}/risk")
def assess_run_risk(
    run_id: str,
    body: PortfolioRiskRequest | IntradayRunRiskRequest,
    db: Session = Depends(get_db),
    _: str = Depends(get_authenticated_actor),
) -> Any:
    """Daily request stays the default; explicit intraday uses the new engine."""
    if db.query(AgentRun.id).filter_by(run_id=run_id).first() is None:
        raise HTTPException(status_code=404, detail="Risk assessment run not found")

    if isinstance(body, IntradayRunRiskRequest):
        from app.services.paper_intraday_risk import assess_intraday_run_risk

        now = _now_utc()
        facts = paper_service.execution_facts(
            db,
            {target.stock_code for target in body.targets},
            now=now,
            clock=_now_utc,
        )
        # Judge the assessment with the post-load time: the provider may have
        # been slow and ``facts.observed_at`` is stamped after it returns.
        view = assess_intraday_run_risk(
            db, run_id, body, facts=facts, now=_now_utc()
        )
        return view.model_dump(mode="json")

    from app.services.paper_risk_assessment import assess_paper_risk, save_risk_request

    try:
        save_risk_request(db, run_id, body)
        return assess_paper_risk(db, run_id, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/agent-runs/{run_id}/approvals/{approval_id}/decide")
def decide_approval(
    run_id: str,
    approval_id: int,
    body: DecideRequest,
    db: Session = Depends(get_db),
    principal: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """审批决策：批准/拒绝（联动模拟盘订单与事件；一次性窗口）。"""
    approval = db.get(ApprovalRecord, approval_id)
    if approval is not None and approval.run_id != run_id:
        raise HTTPException(status_code=404, detail="审批不存在")
    if approval is not None:
        order = (
            db.query(PaperOrder)
            .filter(PaperOrder.approval_id == approval_id)
            .one_or_none()
        )
        if order is not None and order.run_id != run_id:
            raise HTTPException(status_code=404, detail="审批不存在")
    try:
        return paper_service.decide_approval(
            db,
            approval_id,
            body.decision,
            decided_by=principal,
            clock=_now_utc,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PaperOrderNotExecutable as exc:
        raise _translate_order_error(exc) from None


def _stored_iso(value: datetime | None) -> str | None:
    """Render a naive DB timestamp (UTC) explicitly instead of dropping tz."""

    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _approval_order_fields(
    db: Session, approval: ApprovalRecord
) -> dict[str, Any]:
    """Order facts for one approval card, bound to what the order authorized.

    ``risk_settings_version`` comes from the order's activation-stage risk
    check (the evidence that authorized/froze it), falling back to the
    proposal-stage check for a still-pending card.  It is never the account's
    current version, which may have moved since.
    """

    order = (
        db.query(PaperOrder)
        .filter(PaperOrder.approval_id == approval.id)
        .order_by(PaperOrder.id.asc())
        .first()
    )
    if order is None:
        return {
            "order_id": None,
            "execution_mode": None,
            "source": None,
            "risk_settings_version": None,
            "valid_until": None,
            "order_status": None,
        }
    version = _bound_settings_version(db, order.order_id)
    return {
        "order_id": order.order_id,
        "execution_mode": order.execution_mode,
        "source": order.source,
        "risk_settings_version": version,
        "valid_until": _stored_iso(
            order.expires_at
            if order.expires_at is not None
            else approval.expires_at
        ),
        "order_status": order.status,
    }


def _bound_settings_version(db: Session, order_id: str) -> int | None:
    activation = (
        db.query(PaperRiskCheck.settings_version)
        .filter(
            PaperRiskCheck.order_id == order_id,
            PaperRiskCheck.stage == "approve",
        )
        .order_by(PaperRiskCheck.id.desc())
        .first()
    )
    bound = activation[0] if activation is not None else None
    if bound is None:
        latest = (
            db.query(PaperRiskCheck.settings_version)
            .filter(PaperRiskCheck.order_id == order_id)
            .order_by(PaperRiskCheck.id.desc())
            .first()
        )
        bound = latest[0] if latest is not None else None
    return int(bound) if bound is not None else None


@router.get("/agent-runs/{run_id}/approvals")
def list_run_approvals(
    run_id: str,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    rows = (
        db.query(ApprovalRecord)
        .filter(ApprovalRecord.run_id == run_id)
        .order_by(ApprovalRecord.created_at.asc())
        .all()
    )
    return {
        "approvals": [
            {
                "id": row.id,
                "run_id": row.run_id,
                "action": row.action,
                "summary": row.summary,
                "direction": row.direction,
                "target_position_pct": row.target_position_pct,
                "risk_summary": row.risk_summary,
                "expires_at": _iso(row.expires_at),
                "status": row.status,
                "decided_by": row.decided_by,
                "decided_at": _iso(row.decided_at),
                "created_at": _iso(row.created_at),
                # Additive, order-bound fields for the workspace card.
                **_approval_order_fields(db, row),
            }
            for row in rows
        ]
    }


@router.get("/paper/risk-settings", response_model=RiskSettingsView)
def get_paper_risk_settings(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    paper_service.ensure_account(db, commit=False)
    return _risk_settings_payload(get_risk_settings(db))


@router.post(
    "/paper/risk-settings", status_code=201, response_model=RiskSettingsView
)
def save_paper_risk_setting(
    body: SaveRiskSettingRequest,
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """Explicit human save; identity is server-side and CAS-protected."""

    # A pristine DB has no account row (reads no longer commit one), so the
    # first write must materialize the default account itself.
    paper_service.ensure_account(db)
    snapshot = save_risk_setting(
        db,
        body.stock_code,
        body.stop_loss_pct,
        expected_version=body.expected_version,
        actor=actor,
        now=_now_utc(),
    )
    return _risk_settings_payload(snapshot)


@router.get("/paper/quote", response_model=PaperBuyQuote)
def get_paper_buy_quote(
    response: Response,
    stock_code: str = Query(min_length=1, max_length=32),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> PaperBuyQuote:
    from app.agent_runtime.paper.evidence import get_buy_quote
    from app.domain.stock_codes import normalize_stock_code

    try:
        code = normalize_stock_code(stock_code)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response.headers["Cache-Control"] = "no-store"
    return get_buy_quote(db, code, clock=_now_utc)


@router.post("/paper/orders/preview")
def preview_paper_order(
    body: OrderIntentRequest,
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """Read-only pre-check; never creates an order, authorization or freeze."""

    try:
        view = paper_service.preview_manual_order(
            db, body.to_intent(), actor=actor, clock=_now_utc
        )
    except PaperOrderNotExecutable as exc:
        raise _translate_order_error(exc) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return view.model_dump(mode="json")


@router.post("/paper/orders", status_code=201)
def confirm_paper_order(
    body: ConfirmOrderRequest,
    idempotency_key: str = Header(
        ..., alias="Idempotency-Key", min_length=1
    ),
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """Explicit human authorization of a fresh preview."""

    try:
        view = paper_service.confirm_manual_order(
            db,
            body.intent.to_intent(),
            preview_id=body.preview_id,
            idempotency_key=idempotency_key,
            actor=actor,
            clock=_now_utc,
        )
    except PaperOrderNotExecutable as exc:
        raise _translate_order_error(exc) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return view.model_dump(mode="json")


@router.post("/paper/orders/{order_id}/cancel")
def cancel_paper_order(
    order_id: str,
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """A user may cancel any cancellable order of the single account."""

    try:
        view = paper_service.cancel_order(
            db, order_id, actor=actor, run_id=None, now=_now_utc()
        )
    except PaperOrderNotExecutable as exc:
        raise _translate_order_error(exc) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return view.model_dump(mode="json")


@router.post("/paper/match")
def trigger_matching_cycle(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, int]:
    """手动触发撮合循环（确定性；demo 与验收用）。"""
    return paper_service.run_matching_cycle(db)


@router.get("/paper/summary")
def get_paper_summary(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """Complete account, valuation integrity and engine state."""

    paper_service.ensure_account(db, commit=False)
    view = paper_queries.get_paper_summary(db, now=_now_utc())
    return view.model_dump(mode="json")


@router.get("/paper/positions")
def get_paper_positions(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    paper_service.ensure_account(db, commit=False)
    views = paper_queries.get_paper_positions(db, now=_now_utc())
    return {"positions": [view.model_dump(mode="json") for view in views]}


@router.get("/paper/fills")
def get_paper_fills(
    stock_code: str | None = None,
    source: OrderSource | None = None,
    mode: ExecutionMode | None = None,
    status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    order_id: str | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    filters = _record_filters(
        source=source,
        mode=mode,
        status=status,
        date_from=date_from,
        date_to=date_to,
        order_id=order_id,
        stock_code=stock_code,
    )
    return _record_page(
        db,
        "fills",
        filters=filters,
        cursor=cursor,
        limit=limit,
        resource_key="fills",
    )


@router.get("/paper/cash-events")
def get_paper_cash_events(
    source: OrderSource | None = None,
    mode: ExecutionMode | None = None,
    status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    order_id: str | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    filters = _record_filters(
        source=source,
        mode=mode,
        status=status,
        date_from=date_from,
        date_to=date_to,
        order_id=order_id,
    )
    return _record_page(
        db,
        "cash-events",
        filters=filters,
        cursor=cursor,
        limit=limit,
        resource_key="cash_events",
    )


@router.get("/paper/equity")
def get_paper_equity(
    source: OrderSource | None = None,
    mode: ExecutionMode | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    # ``source``/``mode`` are accepted so they can be rejected explicitly
    # (``invalid_filter``) instead of being silently ignored.
    filters = _record_filters(
        source=source,
        mode=mode,
        status=None,
        date_from=date_from,
        date_to=date_to,
        order_id=None,
    )
    return _record_page(
        db,
        "equity",
        filters=filters,
        cursor=cursor,
        limit=limit,
        resource_key="points",
    )


@router.get("/paper/corporate-actions")
def get_paper_corporate_actions(
    source: OrderSource | None = None,
    mode: ExecutionMode | None = None,
    status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """Read-only company-action labels; never a manual accounting endpoint."""

    filters = _record_filters(
        source=source,
        mode=mode,
        status=status,
        date_from=date_from,
        date_to=date_to,
        order_id=None,
    )
    return _record_page(
        db,
        "corporate-actions",
        filters=filters,
        cursor=cursor,
        limit=limit,
        resource_key="corporate_actions",
    )


@router.get("/paper/account")
def get_paper_account(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    return paper_service.account_state(db)


@router.post("/paper/account/mode")
def switch_paper_account_mode(
    body: ExecutionModeRequest,
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """Switch modes only when no order is pending/approved/open."""

    paper_service.ensure_account(db)
    now = _now_utc()
    facts = _control_facts(db, now=now, clock=_now_utc)
    # The provider/corporate-action load above may have been slow; judge the
    # switch with the time after it returned.
    view = paper_control.set_execution_mode(
        db,
        body.execution_mode,
        actor=actor,
        facts=facts,
        now=_now_utc(),
        acknowledge_historical_company_actions=(
            body.acknowledge_historical_company_actions
        ),
    )
    return view.model_dump(mode="json")


@router.post("/paper/account/trading-state")
def set_paper_trading_state(
    body: TradingStateRequest,
    db: Session = Depends(get_db),
    actor: str = Depends(get_authenticated_actor),
) -> dict[str, Any]:
    """Pause/resume new orders, approvals and fills; cancel/expiry stay open."""

    paper_service.ensure_account(db)
    view = paper_control.set_trading_state(
        db, body.paused, actor=actor, now=_now_utc()
    )
    return view.model_dump(mode="json")


@router.get("/paper/engine/health")
def get_paper_engine_health(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    paper_service.ensure_account(db, commit=False)
    return paper_control.read_engine_health(db).model_dump(mode="json")


@router.get("/paper/orders")
def get_paper_orders(
    stock_code: str | None = None,
    status: str | None = None,
    source: OrderSource | None = None,
    mode: ExecutionMode | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    order_id: str | None = None,
    cursor: str | None = None,
    limit: int | None = Query(default=None, ge=1, le=100),
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """Legacy callers keep the numeric historical shape; new filters page."""

    if all(
        value is None
        for value in (stock_code, source, mode, date_from, date_to, order_id, cursor, limit)
    ):
        return {"orders": paper_service.list_orders(db, status=status)}
    filters = _record_filters(
        source=source,
        mode=mode,
        status=status,
        date_from=date_from,
        date_to=date_to,
        order_id=order_id,
        stock_code=stock_code,
    )
    return _record_page(
        db,
        "orders",
        filters=filters,
        cursor=cursor,
        limit=limit,
        resource_key="orders",
    )


@router.get("/paper/events")
def get_paper_events(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """订单与资金事件（append-only，重放审计用）。"""
    order_events = (
        db.query(PaperOrderEvent).order_by(PaperOrderEvent.id.asc()).limit(500).all()
    )
    cash_events = (
        db.query(PaperCashEvent).order_by(PaperCashEvent.seq.asc()).limit(500).all()
    )
    return {
        "order_events": [
            {
                "order_id": e.order_id,
                "seq": e.seq,
                "event_type": e.event_type,
                "detail": e.detail_json,
                "created_at": _iso(e.created_at),
            }
            for e in order_events
        ],
        "cash_events": [
            {
                "seq": e.seq,
                "event_type": e.event_type,
                "amount": float(e.amount),
                "order_id": e.order_id,
                "created_at": _iso(e.created_at),
            }
            for e in cash_events
        ],
    }


@router.get("/paper/performance")
def get_paper_performance(
    date_from: date,
    date_to: date,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """Account-wide close-to-close performance; no legacy ledger reconstruction."""
    from app.agent_runtime.paper.performance import account_performance

    if not 0 <= (date_to - date_from).days <= 365:
        raise HTTPException(status_code=422, detail="请选择不超过 366 个自然日的有效区间")
    return account_performance(db, date_from, date_to, now=_now_utc())


@router.get("/paper/attribution")
def get_attribution(
    start_date: str | None = None,
    end_date: str | None = None,
    run_id: str | None = None,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """盘后归因：组合权益 vs sh.000300 的收益分解（US-3.3）。"""
    from datetime import date, timedelta

    end = end_date or date.today().isoformat()
    start = start_date or (date.fromisoformat(end) - timedelta(days=30)).isoformat()
    benchmark_series: list[float] | None = None
    try:
        from app.services.research_data import fetch_index_kline

        entry = fetch_index_kline("sh.000300", start, end)
        rows = entry["payload"]["kline"]
        benchmark_series = [float(r["close"]) for r in rows] or None
    except Exception:
        benchmark_series = None
    try:
        return paper_service.attribution_report(
            db,
            start,
            end,
            benchmark_series=benchmark_series,
            run_id=run_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/paper/plan")
def get_pre_market_plan(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """盘前计划：待批/已批订单快照（US-3.3）。"""
    return paper_service.pre_market_plan(db)


@router.get("/paper/alerts")
def list_alerts(
    unread_only: bool = False,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """告警列表（US-3.4；阈值可配置，同日去重）。"""
    from app.agent_runtime.alerts import list_alerts as list_alert_rows

    return {"alerts": list_alert_rows(db, unread_only=unread_only)}


@router.post("/paper/alerts/check")
def check_alerts(
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    """手动触发告警条件检查（demo/验收用）。"""
    from app.agent_runtime.alerts import run_alert_checks

    return {"created": run_alert_checks(db)}


@router.post("/paper/alerts/{alert_id}/read")
def read_alert(
    alert_id: int,
    db: Session = Depends(get_db),
    _: str = Depends(get_current_api_key),
) -> dict[str, Any]:
    from app.agent_runtime.alerts import mark_read

    if not mark_read(db, alert_id):
        raise HTTPException(status_code=404, detail="告警不存在")
    return {"id": alert_id, "is_read": True}
