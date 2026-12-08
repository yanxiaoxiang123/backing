"""Task 8: authenticated REST/tool access, modes and legacy compatibility.

Every authenticated/CSRF test builds the same middleware stack as ``main.py``
(session cookie + double-submit CSRF) and uses one file-backed database for
seeding and requests.  Execution facts are injected at the evidence adapter
boundary; no test touches a provider.
"""

import multiprocessing
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app.agent_api.paper import router as paper_router
from app.agent_runtime import artifacts
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    CorporateActionTerms,
    ExecutionFacts,
    QuoteEvidence,
    SecurityRules,
)
from app.api.auth import router as auth_router
from app.config import get_db, settings
from app.error_handlers import register_error_handlers
from app.limiter import limiter
from app.middleware import CsrfMiddleware
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateEntitlement,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderReservation,
    PaperPosition,
)
from app.tools import DEFAULT_REGISTRY

CODE = "sh.600000"
RUN = "run-task8"
TRADE_DATE = date(2026, 11, 17)
NOW = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)  # 10:00 Asia/Shanghai
API_KEY = "task8-test-api-key"


# ---------------------------------------------------------------------------
# shared fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def api(paper_db, monkeypatch):
    """A FastAPI app with main.py's session + CSRF middleware composition."""

    monkeypatch.setattr(settings, "API_KEY", API_KEY)
    session_factory = sessionmaker(
        bind=paper_db.bind, autoflush=False, expire_on_commit=False
    )

    app = FastAPI()
    register_error_handlers(app)
    app.state.limiter = limiter
    app.add_middleware(
        SessionMiddleware,
        secret_key="task8-test-session-secret",
        max_age=3600,
        same_site="lax",
        https_only=False,
    )
    app.add_middleware(CsrfMiddleware)
    app.include_router(auth_router)
    app.include_router(paper_router, prefix="/api/v1")

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    return TestClient(app)


@pytest.mark.parametrize(
    ("market_at", "cache_stale", "expected"),
    [
        (NOW - timedelta(seconds=3), False, None),
        (NOW - timedelta(seconds=30), False, "quote_age_out_of_bounds"),
        (NOW - timedelta(seconds=3), True, "quote_not_fresh"),
        (NOW - timedelta(days=1), False, "quote_market_date_mismatch"),
    ],
)
def test_buy_quote_never_creates_orders_or_authorizes_old_prices(
    paper_db, api, monkeypatch, market_at, cache_stale, expected
):
    from app.services.realtime_service import FetchResult

    _install_now(monkeypatch)
    monkeypatch.setattr(
        "app.agent_runtime.paper.evidence.realtime_service.fetch_quotes",
        lambda codes: FetchResult(
            status="ok", provider="tencent", stale=cache_stale,
            data=[{"symbol": CODE, "name": "浦发银行", "execution": {
                "last_price": "10.25", "previous_close": "10", "volume_lots": "100",
                "market_at": market_at.isoformat(),
            }}],
        ),
    )
    url = "/api/v1/paper/quote?stock_code=600000"
    assert api.get(url).status_code == 401
    _login(api)
    response = api.get(url)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["stock_code"] == CODE
    assert result["reason"] == expected
    assert (result["usable_until"] is not None) == (expected is None)
    if not cache_stale:
        assert result["last_price"] == "10.2500"
        assert result["change_percent"] == "2.5000"
        assert result["stock_name"] == "浦发银行"
    assert paper_db.query(PaperAccount).count() == 0
    assert paper_db.query(PaperOrder).count() == 0
    assert paper_db.query(PaperOrderAuthorization).count() == 0


def _seed_account(db, *, cash="1000000.0000", mode="intraday_snapshot"):
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal(cash),
            initial_cash=Decimal("1000000.0000"),
            execution_mode=mode,
            paused=False,
            revision=0,
            ledger_seq=0,
            risk_settings_version=0,
        )
    )
    db.commit()


def _seed_run(db, run_id=RUN):
    if db.query(AgentRun).filter_by(run_id=run_id).first() is None:
        db.add(AgentRun(run_id=run_id, objective="task 8"))
        db.commit()


def _login(client):
    response = client.post("/api/v1/auth/session", json={"api_key": API_KEY})
    assert response.status_code == 200, response.text
    token = client.cookies.get("csrf_token")
    assert token
    return token


def _quote(code=CODE, *, at=NOW, last="10.0000"):
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal("10.0000"),
        volume_shares=1_000_000,
        market_at=at - timedelta(seconds=3),
        received_at=at - timedelta(seconds=1),
        source_id=f"tencent:{code}:{at.isoformat()}",
        vendor="tencent",
        fingerprint=f"fp-{code}-{last}-{at.isoformat()}",
        status="ok",
        stale=False,
    )


def _rules(code=CODE, *, trade_date=TRADE_DATE):
    return SecurityRules(
        stock_code=code,
        trade_date=trade_date,
        board="main_board",
        ordinary_equity=True,
        suspended=False,
        tick_size=Decimal("0.0100"),
        limit_up=Decimal("11.0000"),
        limit_down=Decimal("9.0000"),
        calendar_evidence_version="calendar-v1",
        security_status_version="security-v1",
        verified=True,
    )


def _install_now(monkeypatch, *, now=NOW):
    from app.tools import execution

    # ``raising=False`` keeps the RED run behavioural before the hook exists.
    monkeypatch.setattr(
        "app.agent_api.paper._now_utc", lambda: now, raising=False
    )
    monkeypatch.setattr(execution, "_now", lambda: now)


def _install_facts(monkeypatch, *, quotes=None, rules=None, now=NOW, actions=None):
    """Inject deterministic evidence at the provider adapter boundary."""

    from app.agent_runtime.paper.ledger import read_account_facts

    def loader(db, stock_codes, *, now: datetime, clock=None):  # noqa: F811
        account = read_account_facts(db, now=now)
        codes = tuple(sorted(stock_codes))
        quote_map = (
            {code: _quote(code, at=now) for code in codes}
            if quotes is None
            else quotes
        )
        rule_map = (
            {code: _rules(code) for code in codes} if rules is None else rules
        )
        return ExecutionFacts(
            account_revision=account.revision,
            quotes=quote_map,
            rules=rule_map,
            prior_volumes={code: 1_000_000 for code in codes},
            actions=actions or CorporateActionBundle(),
            observed_at=now,
        )

    monkeypatch.setattr(
        "app.agent_runtime.paper.evidence.load_execution_facts", loader
    )


def _intent_json(**overrides):
    payload = {
        "stock_code": CODE,
        "side": "buy",
        "quantity": 100,
        "limit_price": "10.0000",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Step 1 named tests
# ---------------------------------------------------------------------------


def test_manual_authenticated_csrf_confirm_flow(paper_db, api, monkeypatch):
    _seed_account(paper_db)
    _install_now(monkeypatch)
    _install_facts(monkeypatch)
    token = _login(api)
    csrf = {"X-CSRF-Token": token}

    denied = api.post(
        "/api/v1/paper/risk-settings",
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "csrf_failed"

    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=csrf,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201, saved.text
    assert saved.json() == {"version": 1, "stops": {CODE: "0.0500"}}

    # An actor supplied by the client is never an accepted request field.
    forged_setting = api.post(
        "/api/v1/paper/risk-settings",
        headers=csrf,
        json={
            "stock_code": CODE,
            "stop_loss_pct": "0.0400",
            "expected_version": 1,
            "actor": "mallory",
        },
    )
    assert forged_setting.status_code == 422

    preview = api.post(
        "/api/v1/paper/orders/preview", headers=csrf, json=_intent_json()
    )
    assert preview.status_code == 200, preview.text
    view = preview.json()
    assert view["risk"]["allowed"] is True, view
    assert view["risk"]["estimated_fees"]["total"] == "5.0100"
    assert isinstance(view["economic_fingerprint"], str)

    forged_confirm = api.post(
        "/api/v1/paper/orders",
        headers={**csrf, "Idempotency-Key": "forged-1"},
        json={
            "intent": _intent_json(actor="mallory"),
            "preview_id": view["preview_id"],
        },
    )
    assert forged_confirm.status_code == 422

    confirmed = api.post(
        "/api/v1/paper/orders",
        headers={**csrf, "Idempotency-Key": "manual-1"},
        json={"intent": _intent_json(), "preview_id": view["preview_id"]},
    )
    assert confirmed.status_code == 201, confirmed.text
    order = confirmed.json()
    assert order["status"] == "open"
    assert order["source"] == "manual"
    assert order["execution_mode"] == "intraday_snapshot"
    assert order["limit_price"] == "10.0000"

    paper_db.expire_all()
    authorization = paper_db.query(PaperOrderAuthorization).one()
    assert authorization.authenticated_by == "session_user"
    reservation = paper_db.query(PaperOrderReservation).one()
    assert reservation.status == "active"
    assert reservation.cash_reserved > 0


def test_same_database_agent_approval_happy_path(
    paper_db, api, monkeypatch, tmp_path
):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    _seed_account(paper_db)
    _seed_run(paper_db)
    _install_now(monkeypatch)
    _install_facts(monkeypatch)
    headers = {"X-API-Key": API_KEY}

    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201, saved.text
    version = saved.json()["version"]

    assessed = api.post(
        f"/api/v1/agent-runs/{RUN}/risk",
        headers=headers,
        json={
            "execution_mode": "intraday_snapshot",
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.0010",
                    "reason": "balanced test target",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": version,
        },
    )
    assert assessed.status_code == 200, assessed.text
    risk = assessed.json()
    assert risk["rejected"] is False, risk
    assert risk["risk_settings_version"] == version
    artifact_id = risk["risk_artifact_id"]
    suggested = risk["orders"][0]
    assert suggested["side"] == "buy"
    assert suggested["quantity"] == 100
    assert suggested["limit_price"] == "10.0000"

    proposal = api.post(
        f"/api/v1/agent-runs/{RUN}/paper-orders",
        headers=headers,
        json={
            "stock_code": CODE,
            "side": "buy",
            "quantity": suggested["quantity"],
            "risk_artifact_id": artifact_id,
            "limit_price": "10.0000",
            "execution_mode": "intraday_snapshot",
            "idempotency_key": "agent-key-1",
        },
    )
    assert proposal.status_code == 201, proposal.text
    proposed = proposal.json()
    assert proposed["status"] == "pending_approval"
    assert proposed["limit_price"] == "10.0000"
    approval_id = proposed["approval_id"]
    order_id = proposed["order_id"]

    paper_db.expire_all()
    assert paper_db.query(PaperOrderReservation).count() == 0

    decided = api.post(
        f"/api/v1/agent-runs/{RUN}/approvals/{approval_id}/decide",
        headers=headers,
        json={"decision": "approved", "decided_by": "mallory"},
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "approved"

    paper_db.expire_all()
    order = paper_db.query(PaperOrder).filter_by(order_id=order_id).one()
    assert order.status == "open"
    assert order.source == "agent"
    reservation = (
        paper_db.query(PaperOrderReservation)
        .filter_by(order_id=order_id)
        .one()
    )
    assert reservation.status == "active"
    assert reservation.cash_reserved > 0
    approval = paper_db.get(ApprovalRecord, approval_id)
    assert approval.decided_by == "api_key"
    authorization = (
        paper_db.query(PaperOrderAuthorization)
        .filter_by(order_id=order_id)
        .one()
    )
    assert authorization.authenticated_by == "api_key"

    # The approval list must describe the bound order, not the current account
    # version.  Bumping the account version (as a later save would) must not
    # rewrite what this approval was authorized against.
    account = paper_db.query(PaperAccount).one()
    account.risk_settings_version = 7
    paper_db.commit()

    listed = api.get(f"/api/v1/agent-runs/{RUN}/approvals", headers=headers)
    assert listed.status_code == 200, listed.text
    card = listed.json()["approvals"][0]
    assert card["id"] == approval_id
    assert card["order_id"] == order_id
    assert card["execution_mode"] == "intraday_snapshot"
    assert card["source"] == "agent"
    assert card["risk_settings_version"] == version
    assert card["order_status"] == "open"
    valid_until = datetime.fromisoformat(card["valid_until"])
    assert valid_until.tzinfo is not None
    assert valid_until == authorization.expires_at.replace(tzinfo=timezone.utc)

    # A second decision must report the stable "already used" code, not the
    # generic paper_order_not_executable fallback.
    repeated = api.post(
        f"/api/v1/agent-runs/{RUN}/approvals/{approval_id}/decide",
        headers=headers,
        json={"decision": "approved"},
    )
    assert repeated.status_code == 409, repeated.text
    assert repeated.json()["error"]["code"] == "approval_already_used"


def test_order_error_mapping_uses_stable_reason_codes():
    from app.agent_api.paper import _translate_order_error
    from app.agent_runtime.paper.errors import (
        PaperOrderNotExecutable,
        PaperOrderNotFound,
    )

    cases = {
        "open_order_conflict:po-1 already open for 600000": "open_order_conflict",
        "approval_already_used: the order already has an authorization fact": (
            "approval_already_used"
        ),
        "stale_account_facts: account changed since the evidence was collected": (
            "stale_account_facts"
        ),
        "risk_blocked:sell_exceeds_available": "sell_exceeds_available",
        "risk_blocked:insufficient_cash": "insufficient_cash",
        "risk_blocked:sell_shares_frozen": "sell_shares_frozen",
        "risk_blocked:sell_not_sellable_t1": "sell_not_sellable_t1",
    }
    for message, expected in cases.items():
        translated = _translate_order_error(PaperOrderNotExecutable(message))
        assert translated.error_code == expected, message
        assert translated.status_code == 409

    # An unknown order-state conflict keeps the stable generic state code.
    state = _translate_order_error(PaperOrderNotExecutable("order_state:filled"))
    assert state.error_code == "order_state_conflict"
    assert state.status_code == 409

    missing = _translate_order_error(PaperOrderNotFound("order_not_found"))
    assert isinstance(missing, PaperOrderNotFound)
    assert missing.status_code == 404


def test_intraday_proposal_parameter_errors_are_422_daily_stays_400(
    paper_db, api, monkeypatch
):
    _seed_account(paper_db)
    _seed_run(paper_db)
    headers = {"X-API-Key": API_KEY}

    intraday = api.post(
        f"/api/v1/agent-runs/{RUN}/paper-orders",
        headers=headers,
        json={
            "stock_code": CODE,
            "side": "buy",
            "quantity": 100,
            "risk_artifact_id": 1,
            "execution_mode": "intraday_snapshot",
            "idempotency_key": "missing-limit",
        },
    )
    assert intraday.status_code == 422, intraday.text
    assert "limit_price" in intraday.json()["error"]["message"]

    paper_db.query(PaperAccount).filter_by(account_id="default").update(
        {"execution_mode": "daily_open"}
    )
    paper_db.commit()
    paper_db.expire_all()
    daily = api.post(
        f"/api/v1/agent-runs/{RUN}/paper-orders",
        headers=headers,
        json={
            "stock_code": CODE,
            "side": "buy",
            "quantity": 150,
            "risk_artifact_id": 1,
        },
    )
    assert daily.status_code == 400, daily.text


def test_agent_allowlist_has_no_manual_confirm_approve_or_save_setting():
    names = DEFAULT_REGISTRY.allowlist
    assert "execution.paper.risk_settings" in names
    for forbidden in ("confirm", "approve", "save"):
        assert not any(forbidden in name for name in names), forbidden
    tools = {tool["name"]: tool for tool in DEFAULT_REGISTRY.list_tools()}
    assert tools["execution.paper.risk_settings"]["permission"] == "read"


# ---------------------------------------------------------------------------
# authentication, legacy defaults and error mapping
# ---------------------------------------------------------------------------


def test_external_api_key_and_missing_auth(paper_db, api, monkeypatch):
    _seed_account(paper_db)
    _install_now(monkeypatch)
    _install_facts(monkeypatch)

    anonymous = api.get("/api/v1/paper/risk-settings")
    assert anonymous.status_code == 401

    keyed = api.get(
        "/api/v1/paper/risk-settings", headers={"X-API-Key": API_KEY}
    )
    assert keyed.status_code == 200, keyed.text
    assert keyed.json() == {"version": 0, "stops": {}}

    preview = api.post(
        "/api/v1/paper/orders/preview",
        headers={"X-API-Key": API_KEY},
        json=_intent_json(),
    )
    assert preview.status_code == 200, preview.text
    # The preview is authenticated but has no saved stop assumption yet.
    assert preview.json()["risk"]["allowed"] is False


def test_old_daily_default_and_intraday_mode_conflict(paper_db, api, monkeypatch):
    from app.services import paper_risk_assessment

    _seed_account(paper_db, mode="daily_open")
    _seed_run(paper_db)
    captured = {}

    def fake_save(db, run_id, body):
        captured["saved"] = (run_id, body)
        return {"id": 1}

    def fake_assess(db, run_id, body):
        captured["assessed"] = run_id
        return {"engine_version": "portfolio-risk-v1"}

    monkeypatch.setattr(paper_risk_assessment, "save_risk_request", fake_save)
    monkeypatch.setattr(paper_risk_assessment, "assess_paper_risk", fake_assess)

    daily = api.post(
        f"/api/v1/agent-runs/{RUN}/risk",
        headers={"X-API-Key": API_KEY},
        json={
            "targets": [
                {"stock_code": CODE, "target_weight": 0.1, "reason": "daily"}
            ]
        },
    )
    assert daily.status_code == 200, daily.text
    assert daily.json()["engine_version"] == "portfolio-risk-v1"
    assert captured["saved"][0] == RUN

    paper_db.query(PaperAccount).filter_by(account_id="default").update(
        {"execution_mode": "intraday_snapshot"}
    )
    paper_db.commit()
    paper_db.expire_all()
    conflict = api.post(
        f"/api/v1/agent-runs/{RUN}/paper-orders",
        headers={"X-API-Key": API_KEY},
        json={
            "stock_code": CODE,
            "side": "buy",
            "quantity": 100,
            "risk_artifact_id": 1,
        },
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "paper_mode_conflict"


def test_old_match_cycle_rejects_intraday_account(paper_db, api):
    _seed_account(paper_db, mode="intraday_snapshot")
    response = api.post("/api/v1/paper/match", headers={"X-API-Key": API_KEY})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "paper_mode_conflict"


def test_order_error_mapping_uses_stable_status_codes(
    paper_db, api, monkeypatch
):
    _seed_account(paper_db, cash="1000.0000")
    _install_now(monkeypatch)
    _install_facts(monkeypatch)
    headers = {"X-API-Key": API_KEY}

    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201

    unaffordable = api.post(
        "/api/v1/paper/orders/preview",
        headers=headers,
        json=_intent_json(),
    )
    assert unaffordable.status_code == 200
    rejected = api.post(
        "/api/v1/paper/orders",
        headers={**headers, "Idempotency-Key": "poor-1"},
        json={
            "intent": _intent_json(),
            "preview_id": unaffordable.json()["preview_id"],
        },
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["error"]["code"] == "insufficient_cash"

    missing = api.post(
        "/api/v1/paper/orders",
        headers={**headers, "Idempotency-Key": "missing-1"},
        json={"intent": _intent_json(), "preview_id": "pc-does-not-exist"},
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "paper_not_found"

    cancel_missing = api.post(
        "/api/v1/paper/orders/mo-does-not-exist/cancel", headers=headers
    )
    assert cancel_missing.status_code == 404

    invalid = api.post(
        "/api/v1/paper/orders/preview",
        headers=headers,
        json=_intent_json(quantity=0),
    )
    assert invalid.status_code == 422

    float_money = api.post(
        "/api/v1/paper/orders/preview",
        headers=headers,
        json=_intent_json(limit_price=10.0),
    )
    assert float_money.status_code == 422

    missing_key = api.post(
        "/api/v1/paper/orders",
        headers=headers,
        json={"intent": _intent_json(), "preview_id": "pc-any"},
    )
    assert missing_key.status_code == 422


def test_quote_and_rule_evidence_errors_map_to_503(
    paper_db, api, monkeypatch
):
    _seed_account(paper_db)
    _install_now(monkeypatch)
    headers = {"X-API-Key": API_KEY}
    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201

    _install_facts(monkeypatch, quotes={})
    no_quote = api.post(
        "/api/v1/paper/orders/preview", headers=headers, json=_intent_json()
    )
    assert no_quote.status_code == 200
    assert no_quote.json()["risk"]["allowed"] is False
    quote_confirm = api.post(
        "/api/v1/paper/orders",
        headers={**headers, "Idempotency-Key": "no-quote-1"},
        json={
            "intent": _intent_json(),
            "preview_id": no_quote.json()["preview_id"],
        },
    )
    assert quote_confirm.status_code == 503, quote_confirm.text
    assert quote_confirm.json()["error"]["code"] == "quote_unavailable"

    _install_facts(monkeypatch, rules={})
    no_rules = api.post(
        "/api/v1/paper/orders/preview", headers=headers, json=_intent_json()
    )
    assert no_rules.status_code == 200
    rules_confirm = api.post(
        "/api/v1/paper/orders",
        headers={**headers, "Idempotency-Key": "no-rules-1"},
        json={
            "intent": _intent_json(),
            "preview_id": no_rules.json()["preview_id"],
        },
    )
    assert rules_confirm.status_code == 503, rules_confirm.text
    assert rules_confirm.json()["error"]["code"] in {
        "rules_unavailable",
        "calendar_unknown",
    }


def _hold_paper_lock(db_path: str, ready, release) -> None:
    """Runs in an independent process; must stay importable by name."""

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.agent_runtime.paper.locking import paper_mutation_lock

    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    session = sessionmaker(bind=engine)()
    try:
        with paper_mutation_lock(session):
            ready.set()
            release.wait(timeout=20)
    finally:
        session.close()
        engine.dispose()


def test_risk_setting_lock_contention_returns_409_busy(paper_db, api):
    _seed_account(paper_db)
    paper_db.commit()
    db_path = str(paper_db.bind.url.database)
    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    holder = context.Process(
        target=_hold_paper_lock, args=(db_path, ready, release)
    )
    holder.start()
    try:
        assert ready.wait(timeout=20)
        response = api.post(
            "/api/v1/paper/risk-settings",
            headers={"X-API-Key": API_KEY},
            json={
                "stock_code": CODE,
                "stop_loss_pct": "0.0500",
                "expected_version": 0,
            },
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "paper_ledger_busy"
    finally:
        release.set()
        holder.join(timeout=20)
        if holder.is_alive():  # pragma: no cover - diagnostic cleanup
            holder.terminate()
            holder.join(timeout=5)
    assert holder.exitcode == 0


def test_daily_proposal_lock_contention_returns_409(paper_db, api, monkeypatch):
    from app.agent_runtime.paper import service as paper_service
    from app.agent_runtime.paper.locking import PaperLockBusy

    _seed_account(paper_db, mode="daily_open")
    _seed_run(paper_db)

    @contextmanager
    def busy(_db):
        raise PaperLockBusy("Paper ledger is being updated; retry")
        yield  # pragma: no cover - unreachable, keeps this a generator

    monkeypatch.setattr(paper_service, "paper_mutation_lock", busy)
    response = api.post(
        f"/api/v1/agent-runs/{RUN}/paper-orders",
        headers={"X-API-Key": API_KEY},
        json={
            "stock_code": CODE,
            "side": "buy",
            "quantity": 100,
            "risk_artifact_id": 1,
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "paper_ledger_busy"


def test_risk_setting_validation_and_version_conflict(paper_db, api):
    _seed_account(paper_db)
    headers = {"X-API-Key": API_KEY}

    invalid = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0000", "expected_version": 0},
    )
    assert invalid.status_code == 422

    first = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert first.status_code == 201

    stale = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0600", "expected_version": 0},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "risk_settings_version_conflict"


def test_mode_and_trading_state_endpoints_persist(paper_db, api, monkeypatch):
    _seed_account(paper_db, mode="daily_open")
    _install_now(monkeypatch)
    _install_facts(monkeypatch)
    headers = {"X-API-Key": API_KEY}

    switched = api.post(
        "/api/v1/paper/account/mode",
        headers=headers,
        json={"execution_mode": "intraday_snapshot"},
    )
    assert switched.status_code == 200, switched.text
    assert switched.json()["execution_mode"] == "intraday_snapshot"
    assert switched.json()["paused"] is False
    paper_db.expire_all()
    assert paper_db.query(PaperAccount).one().ledger_start_at is not None

    paused = api.post(
        "/api/v1/paper/account/trading-state",
        headers=headers,
        json={"paused": True},
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["paused"] is True
    paper_db.expire_all()
    assert paper_db.query(PaperAccount).one().paused is True

    resumed = api.post(
        "/api/v1/paper/account/trading-state",
        headers=headers,
        json={"paused": False},
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["paused"] is False

    health = api.get("/api/v1/paper/engine/health", headers=headers)
    assert health.status_code == 200, health.text
    body = health.json()
    assert {"leader", "market_times", "accounting_blockers", "skipped"} <= set(body)


def test_mode_switch_rejects_in_flight_and_unsettled_assets(
    paper_db, api, monkeypatch
):
    from decimal import Decimal

    from app.models.paper_trading import PaperCorporateEntitlement

    _seed_account(paper_db, mode="daily_open")
    _install_now(monkeypatch)
    _install_facts(monkeypatch)
    headers = {"X-API-Key": API_KEY}
    paper_db.add(
        PaperOrder(
            order_id="api-in-flight",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            stock_code=CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="pending_approval",
        )
    )
    paper_db.commit()

    blocked = api.post(
        "/api/v1/paper/account/mode",
        headers=headers,
        json={"execution_mode": "intraday_snapshot"},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["error"]["code"] == "paper_mode_conflict"

    paper_db.query(PaperOrder).filter_by(order_id="api-in-flight").delete()
    paper_db.add(
        PaperCorporateEntitlement(
            business_key="api-unresolved",
            stock_code=CODE,
            action_type="cash_dividend",
            record_date=TRADE_DATE,
            ex_date=TRADE_DATE,
            cash_per_share=Decimal("0.1000"),
            bonus_ratio=Decimal("0.0000"),
            eligible_quantity=100,
            receivable_cash=Decimal("0.0000"),
            pending_shares=0,
            tax_rate=Decimal("0.0000"),
            implemented=True,
            status="unresolved",
            source_id="api-fixture",
            vendor="fixture",
            terms_checksum="api-checksum",
        )
    )
    paper_db.commit()

    still_blocked = api.post(
        "/api/v1/paper/account/mode",
        headers=headers,
        json={"execution_mode": "intraday_snapshot"},
    )
    assert still_blocked.status_code == 409, still_blocked.text
    assert still_blocked.json()["error"]["code"] == "corporate_action_unresolved"
    paper_db.expire_all()
    assert paper_db.query(PaperAccount).one().execution_mode == "daily_open"


# ---------------------------------------------------------------------------
# Final review ledger I3: explicit historical company-action acknowledgment
# ---------------------------------------------------------------------------


def _seed_legacy_buy(db, *, code=CODE) -> None:
    """A replay-consistent legacy position so enablement's audit can pass."""

    db.add(
        PaperOrder(
            order_id="legacy-buy",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            order_type="limit",
            stock_code=code,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="filled",
            target_trade_date="2026-11-10",
        )
    )
    db.flush()
    db.add(
        PaperFill(
            order_id="legacy-buy",
            fill_seq=1,
            trade_date="2026-11-10",
            price=Decimal("10.0000"),
            quantity=100,
            commission=Decimal("5.0000"),
            stamp_tax=Decimal("0.0000"),
            transfer_fee=Decimal("0.0100"),
            ledger_seq=1,
        )
    )
    db.add(
        PaperCashEvent(
            seq=1,
            event_type="buy",
            amount=Decimal("-1005.0100"),
            order_id="legacy-buy",
            detail_json={},
        )
    )
    db.add(
        PaperPosition(
            stock_code=code,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    account = db.query(PaperAccount).one()
    account.ledger_seq = 1
    db.commit()


def _historical_term() -> CorporateActionTerms:
    return CorporateActionTerms(
        stock_code=CODE,
        business_key="historical-cash-dividend",
        action_type="cash_dividend",
        record_date=date(2026, 10, 1),
        ex_date=date(2026, 10, 2),
        pay_date=date(2026, 10, 10),
        listing_date=None,
        cash_per_share=Decimal("0.1000"),
        tax_rate=Decimal("0.0000"),
        implemented=True,
        source_id="fixture:historical",
        vendor="fixture",
    )


def test_first_intraday_enable_requires_explicit_historical_ack(
    paper_db, api, monkeypatch
):
    _seed_account(paper_db, cash="998994.9900", mode="daily_open")
    _seed_legacy_buy(paper_db)
    _install_now(monkeypatch)
    _install_facts(
        monkeypatch,
        actions=CorporateActionBundle(
            terms=(_historical_term(),), covered=frozenset({CODE})
        ),
    )
    token = _login(api)
    csrf = {"X-CSRF-Token": token}

    denied = api.post(
        "/api/v1/paper/account/mode",
        headers=csrf,
        json={"execution_mode": "intraday_snapshot"},
    )
    assert denied.status_code == 409, denied.text
    error = denied.json()["error"]
    assert error["code"] == "historical_company_actions_required", denied.text
    assert error["historical_company_actions"] == [
        {
            "stock_code": CODE,
            "record_date": "2026-10-01",
            "ex_date": "2026-10-02",
            "action_type": "cash_dividend",
            "business_key": "historical-cash-dividend",
        }
    ]
    paper_db.expire_all()
    account = paper_db.query(PaperAccount).one()
    assert account.execution_mode == "daily_open"
    assert account.ledger_start_at is None
    assert paper_db.query(PaperCorporateEntitlement).count() == 0

    acknowledged = api.post(
        "/api/v1/paper/account/mode",
        headers=csrf,
        json={
            "execution_mode": "intraday_snapshot",
            "acknowledge_historical_company_actions": True,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    paper_db.expire_all()
    account = paper_db.query(PaperAccount).one()
    assert account.execution_mode == "intraday_snapshot"
    assert account.ledger_start_at is not None
    excluded = account.engine_status_json["historical_company_actions_excluded"]
    assert excluded["acknowledged_by"]
    assert excluded["acknowledged_at"] == NOW.isoformat()
    assert [item["business_key"] for item in excluded["items"]] == [
        "historical-cash-dividend"
    ]
    # History is excluded, never silently booked as unresolved/credited.
    assert paper_db.query(PaperCorporateEntitlement).count() == 0


# ---------------------------------------------------------------------------
# Scoped re-review item 11: acknowledgment survives later cycles
# ---------------------------------------------------------------------------


def _reentering_historical_term() -> CorporateActionTerms:
    """Record date before the ledger start, ex-date on/after it."""

    return CorporateActionTerms(
        stock_code=CODE,
        business_key="historical-reentering",
        action_type="cash_dividend",
        record_date=date(2026, 11, 14),
        ex_date=date(2026, 11, 17),
        pay_date=date(2026, 11, 20),
        listing_date=None,
        cash_per_share=Decimal("0.1000"),
        tax_rate=Decimal("0.0000"),
        implemented=True,
        source_id="fixture:historical",
        vendor="fixture",
    )


def test_acknowledged_historical_term_never_reenters_settlement(
    paper_db, api, monkeypatch
):
    from app.agent_runtime.paper import corporate_actions
    from app.agent_runtime.paper.contracts import hard_accounting_blockers

    _seed_account(paper_db, cash="998994.9900", mode="daily_open")
    _seed_legacy_buy(paper_db)
    _install_now(monkeypatch)
    bundle = CorporateActionBundle(
        terms=(_reentering_historical_term(),), covered=frozenset({CODE})
    )
    _install_facts(monkeypatch, actions=bundle)
    token = _login(api)
    csrf = {"X-CSRF-Token": token}

    denied = api.post(
        "/api/v1/paper/account/mode",
        headers=csrf,
        json={"execution_mode": "intraday_snapshot"},
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["error"]["code"] == "historical_company_actions_required"

    acknowledged = api.post(
        "/api/v1/paper/account/mode",
        headers=csrf,
        json={
            "execution_mode": "intraday_snapshot",
            "acknowledge_historical_company_actions": True,
        },
    )
    assert acknowledged.status_code == 200, acknowledged.text
    paper_db.expire_all()
    excluded = paper_db.query(PaperAccount).one().engine_status_json[
        "historical_company_actions_excluded"
    ]
    assert excluded["keys"] == ["historical-reentering"]

    # The coverage window now starts at ledger_start_at, so the same term
    # (record before, ex on the start date) is loaded again by the next cycle.
    result = corporate_actions.settle_corporate_actions(paper_db, bundle, now=NOW)
    assert result.blockers == [], result.blockers
    assert paper_db.query(PaperCorporateEntitlement).count() == 0
    assert (
        hard_accounting_blockers(corporate_actions.corporate_action_blockers(paper_db))
        == []
    )

    # A new manual order is still possible: the account never freezes.
    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=csrf,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201, saved.text
    preview = api.post(
        "/api/v1/paper/orders/preview", headers=csrf, json=_intent_json()
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["risk"]["allowed"] is True, preview.json()["risk"]


def test_first_risk_setting_save_initializes_the_account_on_a_fresh_db(
    paper_db, api
):
    """A clean install has no account row until the first write entrypoint."""

    headers = {"X-API-Key": API_KEY}
    summary = api.get("/api/v1/paper/summary", headers=headers)
    assert summary.status_code == 200, summary.text

    observer = sessionmaker(bind=paper_db.bind)()
    try:
        # The read path must not persist the implicit account.
        assert observer.query(PaperAccount).count() == 0
    finally:
        observer.close()

    saved = api.post(
        "/api/v1/paper/risk-settings",
        headers=headers,
        json={"stock_code": CODE, "stop_loss_pct": "0.0500", "expected_version": 0},
    )
    assert saved.status_code == 201, saved.text

    observer = sessionmaker(bind=paper_db.bind)()
    try:
        assert observer.query(PaperAccount).count() == 1
    finally:
        observer.close()

    settings = api.get("/api/v1/paper/risk-settings", headers=headers)
    assert settings.status_code == 200, settings.text
    assert settings.json() == {"version": 1, "stops": {CODE: "0.0500"}}
