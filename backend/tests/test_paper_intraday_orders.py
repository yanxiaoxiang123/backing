"""Shared preview, human authorization, activation and cancellation.

Task 6 of the intraday paper-trading plan.  Every public entry owns the
account mutation lock and exactly one transaction; previews never create an
executable order, freeze cash/shares or change a risk setting.  All tests use
an isolated temp SQLite file from ``paper_db`` plus injected execution facts;
nothing here touches a provider or ``backend/stock_backtest.db``.
"""

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier, Thread

import pytest
from sqlalchemy.orm import Session as OrmSession

from app.agent_runtime import artifacts
from app.agent_runtime.paper import orders, service
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    ExecutionFacts,
    OrderIntent,
    QuoteEvidence,
    SecurityRules,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import (
    PaperCorporateActionUnresolved,
    PaperLedgerBusy,
    PaperLedgerError,
    PaperIdempotencyConflict,
    PaperOrderNotExecutable,
    PaperRiskSettingsChanged,
)
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.risk_settings import get_risk_settings, save_risk_setting
from app.agent_runtime.stores import create_stores
from app.config import settings as app_settings
from app.domain.risk import RiskLimits
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCorporateEntitlement,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderEvent,
    PaperOrderReservation,
    PaperPosition,
    PaperQuoteEvidence,
    PaperRiskCheck,
    PaperRiskSettings,
)
from app.services.market_data import digest, naive_utc
from app.services.paper_intraday_risk import ENGINE_VERSION, POLICY_VERSION

CODE = "sh.600000"
OTHER = "sh.600001"
RUN = "run-orders"
TRADE_DATE = date(2026, 11, 17)
NOW = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)  # 10:00 Asia/Shanghai
PERMISSIVE = RiskLimits(
    max_single_weight=1,
    max_gross_weight=1,
    minimum_cash_weight=0,
    max_position_loss=1,
    max_portfolio_loss=1,
    max_participation=1,
)


@pytest.fixture(autouse=True)
def _permissive_server_limits(monkeypatch):
    """Keep these tests focused on activation/idempotency, not Task 4 sizing."""

    monkeypatch.setattr(app_settings, "PAPER_RISK_LIMITS", PERMISSIVE)


def _account(db: OrmSession, *, cash: str = "1000000.0000") -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal(cash),
        initial_cash=Decimal("1000000.0000"),
        execution_mode="intraday_snapshot",
        paused=False,
        revision=0,
        ledger_seq=0,
        risk_settings_version=0,
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture()
def book(paper_db):
    """An intraday account with one saved account-wide stop assumption."""

    db = paper_db
    _account(db)
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="setter", now=NOW
    )
    db.expire_all()
    return db


def _quote(code: str = CODE, *, now: datetime = NOW, last: str = "10.0000") -> QuoteEvidence:
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal("10.0000"),
        volume_shares=1_000_000,
        market_at=now - timedelta(seconds=3),
        received_at=now - timedelta(seconds=1),
        source_id=f"tencent:{code}:{now.isoformat()}",
        vendor="tencent",
        fingerprint=f"fp-{code}-{last}-{now.isoformat()}",
        status="ok",
        stale=False,
    )


def _rules(code: str = CODE) -> SecurityRules:
    return SecurityRules(
        stock_code=code,
        trade_date=TRADE_DATE,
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


def _facts(
    db: OrmSession,
    codes: tuple[str, ...] = (CODE,),
    *,
    now: datetime = NOW,
    last: str = "10.0000",
) -> ExecutionFacts:
    account = read_account_facts(db, now=now)
    return ExecutionFacts(
        account_revision=account.revision,
        quotes={code: _quote(code, now=now, last=last) for code in codes},
        rules={code: _rules(code) for code in codes},
        prior_volumes={code: 1_000_000 for code in codes},
        actions=CorporateActionBundle(),
        observed_at=now,
    )


def _intent(
    code: str = CODE,
    side: str = "buy",
    quantity: int = 100,
    price: str = "10.0000",
) -> OrderIntent:
    return OrderIntent(code, side, quantity, Decimal(price))


def _artifact(
    db: OrmSession,
    tmp_path,
    monkeypatch,
    intent: OrderIntent,
    *,
    run_id: str = RUN,
    settings_version: int | None = None,
    as_of: datetime = NOW,
) -> int:
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    version = (
        get_risk_settings(db).version if settings_version is None else settings_version
    )
    payload = {
        "engine_version": ENGINE_VERSION,
        "policy_version": POLICY_VERSION,
        "run_id": run_id,
        "execution_mode": "intraday_snapshot",
        "as_of": as_of.isoformat(),
        "account_id": "default",
        "account_revision": read_account_facts(db, now=as_of).revision,
        "risk_settings_version": version,
        "rejected": False,
        "rejection_reasons": [],
        "orders": [
            {
                "stock_code": intent.stock_code,
                "side": intent.side,
                "quantity": intent.quantity,
                "limit_price": format(intent.limit_price, "f"),
                "execution_mode": "intraday_snapshot",
                "economic_fingerprint": economic_fingerprint(intent),
            }
        ],
        "evidence": {},
        "evidence_sha256": digest({}),
    }
    record = artifacts.emit_artifact(
        create_stores(db),
        run_id,
        "portfolio_risk_assessment",
        f"risk-{run_id}-{as_of.timestamp()}.json",
        payload,
    )
    assert record is not None
    return int(record["id"])


def _preview(db: OrmSession, intent: OrderIntent, *, actor: str = "alice", facts=None, now=NOW):
    return orders.preview_manual_order(
        db,
        intent,
        actor=actor,
        facts=facts or _facts(db, now=now),
        now=now,
    )


def _confirm(
    db: OrmSession,
    intent: OrderIntent,
    preview_id: str,
    *,
    key: str = "k-1",
    actor: str = "alice",
    facts=None,
    now=NOW,
):
    return orders.confirm_manual_order(
        db,
        intent,
        preview_id=preview_id,
        idempotency_key=key,
        actor=actor,
        facts=facts or _facts(db, now=now),
        now=now,
    )


# ---------------------------------------------------------------------------
# Step 1 tests
# ---------------------------------------------------------------------------


def test_preview_has_no_order_authorization_or_reservation(book):
    db = book
    intent = _intent()
    account = db.query(PaperAccount).one()
    revision = account.revision
    view = _preview(db, intent)

    assert view.expires_at == NOW + timedelta(seconds=30)
    assert view.economic_fingerprint == economic_fingerprint(intent)
    assert view.account_revision == revision
    assert view.risk_settings_version == 1
    assert view.risk["allowed"] is True, view.risk
    assert view.risk["reason_code"] == "ok"
    assert view.risk["estimated_fees"]["total"] == "5.0100"

    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    assert db.query(PaperOrderReservation).count() == 0
    check = db.query(PaperRiskCheck).one()
    assert check.stage == "preview"
    assert check.allowed is True
    assert check.input_json["expires_at"] == (NOW + timedelta(seconds=30)).isoformat()
    assert db.query(PaperQuoteEvidence).count() == 1

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.cash == Decimal("1000000.0000")
    assert account.revision == revision
    assert get_risk_settings(db).version == 1
    assert db.query(PaperRiskSettings).count() == 1


def test_confirm_binds_human_and_freezes_once(book):
    db = book
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)
    view = _confirm(db, intent, preview.preview_id, facts=facts)

    order = db.query(PaperOrder).one()
    assert view.order_id == order.order_id
    assert view.status == "open"
    assert view.source == "manual"
    assert view.economic_fingerprint == economic_fingerprint(intent)
    assert order.run_id is None
    assert order.execution_mode == "intraday_snapshot"
    assert order.status == "open"
    assert order.activated_at is not None

    authorization = db.query(PaperOrderAuthorization).one()
    assert authorization.authenticated_by == "alice"
    assert authorization.source == "manual"
    assert authorization.status == "active"
    assert authorization.params_fingerprint == economic_fingerprint(intent)

    reservation = db.query(PaperOrderReservation).one()
    assert reservation.status == "active"
    assert reservation.cash_reserved == Decimal("1005.0100")
    assert reservation.shares_reserved == 0

    db.expire_all()
    account = db.query(PaperAccount).one()
    # A freeze is not a cash spend; only the reservation changed revision.
    assert account.cash == Decimal("1000000.0000")
    assert account.revision == 2

    again = _confirm(db, intent, preview.preview_id, facts=facts)
    assert again.order_id == view.order_id
    assert db.query(PaperOrderAuthorization).count() == 1
    assert db.query(PaperOrderReservation).count() == 1
    assert db.query(PaperOrder).count() == 1


def test_retry_same_intent_with_new_preview_returns_original_order(
    book, tmp_path, monkeypatch
):
    db = book
    intent = _intent()
    facts = _facts(db)
    first = _confirm(db, intent, _preview(db, intent, facts=facts).preview_id, facts=facts)

    # A fresh preview is created after the order is already open (so its own
    # risk view reports the open conflict), but the idempotency key wins.
    second_preview = _preview(db, intent, facts=facts)
    again = _confirm(db, intent, second_preview.preview_id, facts=facts)
    assert again.order_id == first.order_id
    assert db.query(PaperOrder).count() == 1

    with pytest.raises(PaperIdempotencyConflict):
        _confirm(db, _intent(price="10.0100"), second_preview.preview_id, facts=facts)

    # A different operation domain (agent propose) never reuses confirm's key.
    db.add(AgentRun(run_id="run-op", objective="operation domain"))
    db.commit()
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent, run_id="run-op")
    after_confirm = _facts(db)
    proposed = orders.propose_intraday_order(
        db,
        intent,
        run_id="run-op",
        risk_artifact_id=artifact_id,
        idempotency_key="k-1",
        actor="alice",
        facts=after_confirm,
        now=NOW,
    )
    assert proposed.order_id != first.order_id
    assert proposed.status == "pending_approval"

    # A different principal with the same key is an independent operation.
    orders.cancel_paper_order(db, first.order_id, actor="alice", run_id=None, now=NOW)
    bob_facts = _facts(db)
    bob_preview = _preview(db, intent, actor="bob", facts=bob_facts)
    bob = _confirm(
        db, intent, bob_preview.preview_id, key="k-1", actor="bob", facts=bob_facts
    )
    assert bob.order_id != first.order_id
    assert db.query(PaperOrder).count() == 3


def test_agent_proposal_only_reserves_after_human_approval(book, tmp_path, monkeypatch):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="agent proposal"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)

    view = orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).one()
    assert view.order_id == order.order_id
    assert view.status == "pending_approval"
    assert order.source == "agent"
    assert order.run_id == RUN
    assert order.risk_artifact_id == artifact_id
    assert order.approval_id == approval.id
    assert order.activated_at is None
    assert approval.status == "pending"
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    assert db.query(PaperRiskCheck).one().stage == "propose"

    approved = orders.decide_intraday_approval(
        db, approval.id, "approved", actor="bob", facts=facts, now=NOW
    )
    db.expire_all()
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).one()
    assert approved.status == "open"
    assert order.status == "open"
    assert order.activated_at is not None
    assert approval.status == "approved"
    assert approval.decided_by == "bob"
    reservation = db.query(PaperOrderReservation).one()
    assert reservation.status == "active"
    assert reservation.cash_reserved == Decimal("1005.0100")
    authorization = db.query(PaperOrderAuthorization).one()
    assert authorization.approval_id == approval.id
    assert authorization.source == "agent"
    assert authorization.authenticated_by == "bob"


# ---------------------------------------------------------------------------
# Step 4 (additional named scenarios)
# ---------------------------------------------------------------------------


def test_expired_preview_and_changed_account_reject(book):
    db = book
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)

    boundary = NOW + timedelta(seconds=30)
    with pytest.raises(PaperOrderNotExecutable) as expired:
        _confirm(db, intent, preview.preview_id, facts=facts, now=boundary)
    assert "preview_expired" in str(expired.value.detail)
    assert db.query(PaperOrder).count() == 0

    preview = _preview(db, intent, facts=facts)
    account = db.query(PaperAccount).one()
    account.revision += 1
    db.commit()
    changed = _facts(db)
    with pytest.raises(PaperOrderNotExecutable) as stale:
        _confirm(db, intent, preview.preview_id, facts=changed)
    assert "preview_stale" in str(stale.value.detail)
    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderReservation).count() == 0

    # A settings-version change invalidates the preview explicitly.
    preview = _preview(db, intent, facts=changed)
    save_risk_setting(
        db, OTHER, Decimal("0.0600"), expected_version=1, actor="alice", now=NOW
    )
    with pytest.raises(PaperRiskSettingsChanged):
        _confirm(db, intent, preview.preview_id, facts=_facts(db))
    assert db.query(PaperOrder).count() == 0


def test_setting_mismatch_never_updates_setting(paper_db):
    db = paper_db
    _account(db)
    facts = _facts(db)
    intent = _intent()
    preview = _preview(db, intent, facts=facts)
    assert preview.risk["allowed"] is False
    assert preview.risk["reason_code"] == "risk_settings_missing"

    with pytest.raises(PaperOrderNotExecutable) as rejected:
        _confirm(db, intent, preview.preview_id, facts=facts)
    assert "risk_settings_missing" in str(rejected.value.detail)
    assert db.query(PaperRiskSettings).count() == 0
    assert get_risk_settings(db).version == 0
    assert db.query(PaperOrder).count() == 0


def test_cancel_is_idempotent_but_filled_conflicts(book):
    db = book
    intent = _intent()
    facts = _facts(db)
    view = _confirm(db, intent, _preview(db, intent, facts=facts).preview_id, facts=facts)

    cancelled = orders.cancel_paper_order(
        db, view.order_id, actor="alice", run_id=None, now=NOW
    )
    assert cancelled.status == "cancelled"
    assert db.query(PaperOrderReservation).one().status == "released"
    assert db.query(PaperOrderAuthorization).one().status == "revoked"
    events = db.query(PaperOrderEvent).count()
    account = db.query(PaperAccount).one()
    revision = account.revision

    again = orders.cancel_paper_order(
        db, view.order_id, actor="alice", run_id=None, now=NOW
    )
    assert again.status == "cancelled"
    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.revision == revision
    assert db.query(PaperOrderEvent).count() == events

    db.add(
        PaperOrder(
            order_id="filled-1",
            run_id=None,
            source="manual",
            execution_mode="intraday_snapshot",
            order_type="limit",
            stock_code=OTHER,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="filled",
        )
    )
    db.commit()
    with pytest.raises(PaperOrderNotExecutable) as conflict:
        orders.cancel_paper_order(db, "filled-1", actor="alice", run_id=None, now=NOW)
    assert "filled" in str(conflict.value.detail)
    assert (
        db.query(PaperOrder).filter_by(order_id="filled-1").one().status == "filled"
    )


def test_two_connections_compete_for_last_cash(paper_db):
    db = paper_db
    _account(db, cash="1500.0000")
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="setter", now=NOW
    )
    save_risk_setting(
        db, OTHER, Decimal("0.0500"), expected_version=1, actor="setter", now=NOW
    )
    db.expire_all()
    facts = _facts(db, (CODE, OTHER))
    first_preview = _preview(db, _intent(CODE), facts=facts)
    second_preview = _preview(db, _intent(OTHER), facts=facts)

    engine = db.get_bind()
    barrier = Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def run(code: str, preview_id: str) -> None:
        session = OrmSession(bind=engine, autoflush=False)
        try:
            barrier.wait(timeout=5)
            try:
                view = orders.confirm_manual_order(
                    session,
                    _intent(code),
                    preview_id=preview_id,
                    idempotency_key=f"race-{code}",
                    actor="alice",
                    facts=facts,
                    now=NOW,
                )
                outcomes.append(("ok", view))
            except PaperLedgerError as exc:
                outcomes.append(("error", exc))
        finally:
            session.close()

    workers = [
        Thread(target=run, args=(CODE, first_preview.preview_id)),
        Thread(target=run, args=(OTHER, second_preview.preview_id)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
    assert not any(worker.is_alive() for worker in workers)

    successes = [value for status, value in outcomes if status == "ok"]
    failures = [value for status, value in outcomes if status == "error"]
    assert len(successes) == 1, outcomes
    assert len(failures) == 1, outcomes
    db.expire_all()
    assert db.query(PaperOrder).count() == 1
    assert db.query(PaperOrderReservation).filter_by(status="active").count() == 1
    assert db.query(PaperAccount).one().cash == Decimal("1500.0000")


def test_failure_after_authorization_flush_rolls_back_all_rows(book, monkeypatch):
    db = book
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)
    account = db.query(PaperAccount).one()
    revision, cash = account.revision, account.cash

    def fail_after_authorization(*_args, **_kwargs):
        raise RuntimeError("injected failure after authorization flush")

    monkeypatch.setattr(orders, "_write_opened_event", fail_after_authorization)
    with pytest.raises(RuntimeError, match="after authorization flush"):
        _confirm(db, intent, preview.preview_id, facts=facts)

    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperOrderEvent).count() == 0
    assert db.query(PaperRiskCheck).filter_by(stage="activation").count() == 0
    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.cash == cash
    assert account.revision == revision
    check = db.query(PaperRiskCheck).filter_by(check_id=preview.preview_id).one()
    assert check.input_json.get("consumed_at") is None


def test_approval_cannot_cross_run_or_reuse_terminal_order(
    book, tmp_path, monkeypatch
):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="run a"))
    db.add(AgentRun(run_id="run-b", objective="run b"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).one()

    rogue = ApprovalRecord(
        run_id="run-b",
        action="paper.order",
        summary="cross-run approval",
        status="pending",
    )
    db.add(rogue)
    db.flush()
    order.approval_id = rogue.id
    db.commit()
    with pytest.raises(PaperOrderNotExecutable) as cross_run:
        orders.decide_intraday_approval(
            db, rogue.id, "approved", actor="bob", facts=facts, now=NOW
        )
    assert "run" in str(cross_run.value.detail)
    assert db.query(PaperOrderReservation).count() == 0

    order.approval_id = approval.id
    db.commit()
    orders.decide_intraday_approval(
        db, approval.id, "approved", actor="bob", facts=facts, now=NOW
    )
    assert db.query(PaperOrderReservation).count() == 1
    assert db.query(PaperOrderAuthorization).count() == 1

    with pytest.raises(PaperOrderNotExecutable):
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=facts, now=NOW
        )

    # Even if a terminal card is put back to pending, the used authorization
    # fact prevents a second activation/freeze.
    db.expire_all()
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).filter_by(run_id=RUN).one()
    order.status = "pending_approval"
    order.activated_at = None
    approval.status = "pending"
    db.commit()
    with pytest.raises(PaperOrderNotExecutable) as reused:
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=facts, now=NOW
        )
    assert "authoriz" in str(reused.value.detail).lower()
    assert db.query(PaperOrderReservation).count() == 1
    assert db.query(PaperOrderAuthorization).count() == 1


def test_old_settings_version_invalidates_pending_proposal(
    book, tmp_path, monkeypatch
):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="settings change"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()

    save_risk_setting(
        db, OTHER, Decimal("0.0600"), expected_version=1, actor="alice", now=NOW
    )
    # The caller's facts are now stale as well, but the settings-version change
    # must be reported explicitly instead of hiding behind stale_account_facts.
    with pytest.raises(PaperRiskSettingsChanged) as changed_error:
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=facts, now=NOW
        )
    assert changed_error.value.error_code == "risk_settings_changed"

    db.expire_all()
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).one()
    assert order.status == "expired"
    assert order.trigger_note == "risk_settings_changed"
    assert approval.status == "expired"
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    with pytest.raises(PaperOrderNotExecutable):
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=_facts(db), now=NOW
        )


def test_settings_change_invalidation_uses_one_commit(book, tmp_path, monkeypatch):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="one commit"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()
    save_risk_setting(
        db, OTHER, Decimal("0.0600"), expected_version=1, actor="alice", now=NOW
    )

    commits = {"count": 0}
    rollbacks = {"count": 0}
    original_commit = db.commit
    original_rollback = db.rollback

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    monkeypatch.setattr(db, "commit", counting_commit)
    monkeypatch.setattr(db, "rollback", counting_rollback)
    with pytest.raises(PaperRiskSettingsChanged):
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=facts, now=NOW
        )

    # Invalidation is written once, by the public entry's own transaction,
    # and the internal decision helper never commits on its own.
    assert commits["count"] == 1
    # A pre-fix flow raised inside ``_run`` (commit 0, rollback 1); the fixed
    # flow commits the invalidation once and never rolls that transaction back.
    assert rollbacks["count"] == 0
    db.expire_all()
    order = db.query(PaperOrder).one()
    approval = db.query(ApprovalRecord).one()
    assert order.status == "expired"
    assert order.trigger_note == "risk_settings_changed"
    assert approval.status == "expired"
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0


def test_same_preview_with_new_key_is_preview_used(book):
    db = book
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)
    first = _confirm(db, intent, preview.preview_id, key="k-1", facts=facts)
    assert first.status == "open"

    with pytest.raises(PaperOrderNotExecutable) as reused:
        _confirm(db, intent, preview.preview_id, key="k-2")
    assert "preview_used" in str(reused.value.detail)
    assert db.query(PaperOrder).count() == 1
    assert db.query(PaperOrderAuthorization).count() == 1
    assert db.query(PaperOrderReservation).count() == 1


def test_failed_approval_stays_pending_without_freeze(book, tmp_path, monkeypatch):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="approval failure"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()
    account = db.query(PaperAccount).one()
    account.cash = Decimal("0.0000")
    account.revision += 1
    db.commit()

    with pytest.raises(PaperOrderNotExecutable) as rejected:
        orders.decide_intraday_approval(
            db, approval.id, "approved", actor="bob", facts=_facts(db), now=NOW
        )
    assert "risk_blocked" in str(rejected.value.detail)
    db.expire_all()
    assert db.query(PaperOrder).one().status == "pending_approval"
    assert db.query(ApprovalRecord).one().status == "pending"
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0


def test_agent_cancel_is_limited_to_its_run(book, tmp_path, monkeypatch):
    db = book
    db.add(AgentRun(run_id=RUN, objective="agent cancel"))
    db.add(AgentRun(run_id="run-other", objective="other run"))
    db.commit()
    intent = _intent()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    proposal = orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    manual_intent = _intent(CODE)
    manual_facts = _facts(db)
    manual = _confirm(
        db,
        manual_intent,
        _preview(db, manual_intent, facts=manual_facts).preview_id,
        key="manual-1",
        facts=manual_facts,
    )

    with pytest.raises(PaperOrderNotExecutable):
        orders.cancel_paper_order(
            db, manual.order_id, actor="agent", run_id=RUN, now=NOW
        )
    with pytest.raises(PaperOrderNotExecutable):
        orders.cancel_paper_order(
            db, proposal.order_id, actor="agent", run_id="run-other", now=NOW
        )
    cancelled = orders.cancel_paper_order(
        db, proposal.order_id, actor="agent", run_id=RUN, now=NOW
    )
    assert cancelled.status == "cancelled"
    db.expire_all()
    approval = db.query(ApprovalRecord).one()
    assert approval.status == "expired"
    # A still-pending card records who actually terminated it.
    assert approval.decided_by == "agent"
    assert approval.decided_at == naive_utc(NOW)
    assert db.query(PaperOrderReservation).count() == 1  # only the manual order


def test_agent_cancel_preserves_the_approving_humans_decision(book, tmp_path, monkeypatch):
    db = book
    db.add(AgentRun(run_id=RUN, objective="approved then cancelled"))
    db.commit()
    intent = _intent()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    proposal = orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-approved",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()
    orders.decide_intraday_approval(
        db, approval.id, "approved", actor="alice", facts=facts, now=NOW
    )
    db.expire_all()
    approval = db.query(ApprovalRecord).one()
    decided_at = approval.decided_at
    assert approval.status == "approved"
    assert approval.decided_by == "alice"

    cancelled = orders.cancel_paper_order(
        db,
        proposal.order_id,
        actor="agent_runtime",
        run_id=RUN,
        now=NOW + timedelta(seconds=10),
    )
    assert cancelled.status == "cancelled"
    db.expire_all()
    approval = db.query(ApprovalRecord).one()
    assert approval.status == "expired"
    # The audit trail keeps the human authorizer, not the cancelling machine.
    assert approval.decided_by == "alice"
    assert approval.decided_at == decided_at


def test_lock_contention_maps_to_busy_without_writes(book, monkeypatch):
    db = book
    intent = _intent()
    facts = _facts(db)

    from app.agent_runtime.paper.locking import PaperLockBusy

    @contextmanager
    def busy(_db):
        raise PaperLockBusy("Paper ledger is being updated; retry")
        yield  # pragma: no cover - unreachable, keeps this a generator

    monkeypatch.setattr(orders, "paper_mutation_lock", busy)
    with pytest.raises(PaperLedgerBusy):
        orders.preview_manual_order(db, intent, actor="alice", facts=facts, now=NOW)
    assert db.query(PaperRiskCheck).count() == 0
    assert db.query(PaperQuoteEvidence).count() == 0
    assert db.query(PaperOrder).count() == 0


def test_corporate_blocker_prevents_activation(book):
    db = book
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)
    assert preview.risk["allowed"] is True

    account = db.query(PaperAccount).one()
    account.engine_status_json = {
        "corporate_action_blockers": ["corporate_action_unresolved:bk-1"]
    }
    db.commit()

    with pytest.raises(PaperCorporateActionUnresolved) as blocked:
        _confirm(db, intent, preview.preview_id, facts=facts)
    assert "corporate_action_unresolved" in str(blocked.value.detail)
    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderReservation).count() == 0


def test_second_pending_proposal_conflicts_at_approval(book, tmp_path, monkeypatch):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="first proposal"))
    db.add(AgentRun(run_id="run-2", objective="second proposal"))
    db.commit()
    facts = _facts(db)
    first_artifact = _artifact(db, tmp_path, monkeypatch, intent, run_id=RUN)
    second_artifact = _artifact(
        db, tmp_path, monkeypatch, intent, run_id="run-2"
    )
    first = orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=first_artifact,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    second = orders.propose_intraday_order(
        db,
        intent,
        run_id="run-2",
        risk_artifact_id=second_artifact,
        idempotency_key="p-2",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    # Multiple pending proposals are allowed and neither one freezes cash.
    assert db.query(PaperOrderReservation).count() == 0
    first_approval = db.query(ApprovalRecord).filter_by(run_id=RUN).one()
    second_approval = db.query(ApprovalRecord).filter_by(run_id="run-2").one()

    orders.decide_intraday_approval(
        db, first_approval.id, "approved", actor="bob", facts=facts, now=NOW
    )
    with pytest.raises(PaperOrderNotExecutable) as conflict:
        orders.decide_intraday_approval(
            db,
            second_approval.id,
            "approved",
            actor="bob",
            facts=_facts(db),
            now=NOW,
        )
    assert "open_order_conflict" in str(conflict.value.detail)
    db.expire_all()
    assert (
        db.query(PaperOrder).filter_by(order_id=second.order_id).one().status
        == "pending_approval"
    )
    assert (
        db.query(PaperOrder).filter_by(order_id=first.order_id).one().status == "open"
    )
    assert db.query(PaperOrderReservation).count() == 1


def test_service_decide_delegates_intraday_orders_to_orders(
    book, tmp_path, monkeypatch
):
    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="delegation"))
    db.commit()
    facts = _facts(db)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=facts,
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()

    result = service.decide_approval(
        db, approval.id, "approved", decided_by="bob", facts=facts, now=NOW
    )
    assert result["status"] == "approved"
    assert result["order_id"] == db.query(PaperOrder).one().order_id
    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert db.query(PaperOrderReservation).one().status == "active"


# ---------------------------------------------------------------------------
# Final review C2 / I1 / I3: approval facts, soft blockers, artifact ageing
# ---------------------------------------------------------------------------


PENDING_CODE = "sh.600002"


def test_approval_loads_facts_for_held_and_pending_codes(book, tmp_path, monkeypatch):
    """A buy approval must collect every retained asset, not only its own code."""

    db = book
    db.add(
        PaperPosition(
            stock_code=OTHER,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    db.add(
        PaperOrder(
            order_id="pending-other-code",
            run_id=None,
            source="manual",
            execution_mode="intraday_snapshot",
            order_type="limit",
            stock_code=PENDING_CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="pending_approval",
        )
    )
    db.add(AgentRun(run_id=RUN, objective="approval coverage"))
    db.commit()
    save_risk_setting(
        db,
        OTHER,
        Decimal("0.0500"),
        expected_version=get_risk_settings(db).version,
        actor="setter",
        now=NOW,
    )
    intent = _intent()
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-1",
        actor="agent",
        facts=_facts(db, codes=(CODE, OTHER, PENDING_CODE)),
        now=NOW,
    )
    approval = db.query(ApprovalRecord).filter_by(run_id=RUN).one()

    requested: list[set[str]] = []

    def loader(db_session, stock_codes, *, now, clock=None):
        requested.append(set(stock_codes))
        account = read_account_facts(db_session, now=now)
        codes = sorted(set(stock_codes))
        return ExecutionFacts(
            account_revision=account.revision,
            quotes={code: _quote(code, now=now) for code in codes},
            rules={code: _rules(code) for code in codes},
            prior_volumes={code: 1_000_000 for code in codes},
            actions=CorporateActionBundle(),
            observed_at=now,
        )

    monkeypatch.setattr(
        "app.agent_runtime.paper.evidence.load_execution_facts", loader
    )
    result = service.decide_approval(
        db, approval.id, "approved", decided_by="bob", now=NOW
    )

    assert result["status"] == "approved"
    assert requested, "approval did not load execution facts"
    assert {CODE, OTHER, PENDING_CODE} <= requested[0]
    db.expire_all()
    assert db.query(PaperOrder).filter_by(order_id=result["order_id"]).one().status == "open"


def _soft_entitlement(
    db: OrmSession,
    *,
    business_key: str = "soft-receivable",
    receivable: str = "12.0000",
    pending_shares: int = 0,
) -> PaperCorporateEntitlement:
    row = PaperCorporateEntitlement(
        business_key=business_key,
        stock_code=OTHER,
        action_type="cash_dividend",
        record_date=date(2026, 11, 10),
        ex_date=date(2026, 11, 11),
        pay_date=date(2026, 11, 20),
        cash_per_share=Decimal("0.1000"),
        bonus_ratio=Decimal("0.0000"),
        eligible_quantity=120,
        receivable_cash=Decimal(receivable),
        pending_shares=pending_shares,
        tax_rate=Decimal("0.0000"),
        implemented=True,
        status="receivable",
        source_id="fixture:soft",
        vendor="fixture",
        terms_checksum="soft-checksum",
    )
    db.add(row)
    db.commit()
    return row


def test_soft_receivable_and_pending_shares_do_not_block_new_buy(book):
    """Outstanding receivables/pending shares are representable assets."""

    db = book
    _soft_entitlement(db, receivable="12.0000", pending_shares=40)
    intent = _intent()
    facts = _facts(db, codes=(CODE, OTHER))

    preview = _preview(db, intent, facts=facts)
    assert preview.risk["allowed"] is True, (
        preview.risk["gates"],
        preview.risk["reason_code"],
    )
    assert "corporate_action_receivable_unsettled" not in preview.risk["gates"]
    assert any(
        gate.startswith("corporate_action_receivable_unsettled")
        for gate in preview.risk["soft_blockers"]
    )

    confirmed = _confirm(db, intent, preview.preview_id, facts=facts)
    assert confirmed.status == "open"


def test_hard_corporate_blocker_still_rejects_activation(book):
    """Unresolved actions remain a hard trading gate."""

    db = book
    account = db.query(PaperAccount).one()
    account.engine_status_json = {
        "corporate_action_blockers": ["corporate_action_unresolved:bk-1"]
    }
    db.commit()
    intent = _intent()
    facts = _facts(db)

    preview = _preview(db, intent, facts=facts)
    assert preview.risk["allowed"] is False
    assert any(
        gate.startswith("corporate_action_unresolved")
        for gate in preview.risk["gates"]
    )
    with pytest.raises(PaperOrderNotExecutable) as blocked:
        _confirm(db, intent, preview.preview_id, facts=facts)
    assert "corporate_action_unresolved" in str(blocked.value.detail)


def test_aged_artifact_is_revalidated_against_current_risk(book, tmp_path, monkeypatch):
    """The 300 s assessment age alone must not make an otherwise valid approval fail."""

    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="aged artifact"))
    db.commit()
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent, as_of=NOW)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-aged",
        actor="agent",
        facts=_facts(db),
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()

    later = NOW + timedelta(seconds=400)
    view = orders.decide_intraday_approval(
        db,
        approval.id,
        "approved",
        actor="bob",
        facts=_facts(db, now=later),
        now=later,
    )
    assert view.status == "open"
    check = db.query(PaperRiskCheck).filter_by(stage="approve").one()
    assert check.allowed is True
    assert datetime.fromisoformat(check.input_json["observed_at"]) == later


def test_aged_artifact_with_failing_current_risk_stays_pending(book, tmp_path, monkeypatch):
    """Current facts decide; a failed re-evaluation leaves the proposal pending."""

    db = book
    intent = _intent()
    db.add(AgentRun(run_id=RUN, objective="aged artifact failure"))
    db.commit()
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent, as_of=NOW)
    orders.propose_intraday_order(
        db,
        intent,
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="p-aged-fail",
        actor="agent",
        facts=_facts(db),
        now=NOW,
    )
    approval = db.query(ApprovalRecord).one()

    account = db.query(PaperAccount).one()
    account.cash = Decimal("100.0000")
    account.revision = int(account.revision or 0) + 1
    db.commit()

    later = NOW + timedelta(seconds=400)
    with pytest.raises(PaperOrderNotExecutable) as blocked:
        orders.decide_intraday_approval(
            db,
            approval.id,
            "approved",
            actor="bob",
            facts=_facts(db, now=later),
            now=later,
        )
    assert "risk_blocked" in str(blocked.value.detail)
    db.expire_all()
    assert db.query(ApprovalRecord).one().status == "pending"
    assert db.query(PaperOrder).one().status == "pending_approval"
    assert db.query(PaperOrderAuthorization).count() == 0


def test_paused_account_rejects_confirm_and_agent_proposal(
    book, tmp_path, monkeypatch
):
    db = book
    db.add(AgentRun(run_id=RUN, objective="paused account"))
    db.commit()
    intent = _intent()
    facts = _facts(db)
    preview = _preview(db, intent, facts=facts)
    artifact_id = _artifact(db, tmp_path, monkeypatch, intent)

    account = db.query(PaperAccount).one()
    account.paused = True
    db.commit()
    db.expire_all()

    with pytest.raises(PaperLedgerError) as confirm_blocked:
        _confirm(db, intent, preview.preview_id, facts=facts)
    assert confirm_blocked.value.error_code == "paper_paused"

    with pytest.raises(PaperLedgerError) as proposal_blocked:
        orders.propose_intraday_order(
            db,
            intent,
            run_id=RUN,
            risk_artifact_id=artifact_id,
            idempotency_key="paused-1",
            actor="agent",
            facts=facts,
            now=NOW,
        )
    assert proposal_blocked.value.error_code == "paper_paused"

    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderReservation).count() == 0
