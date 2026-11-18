"""Snapshot matching cycle and whole-fill concurrency for intraday paper orders.

Task 7 of the intraday paper-trading plan.  Market data is always injected as
``ExecutionFacts``/``QuoteQualification``; every test uses the isolated
temporary SQLite database from ``paper_db`` and never touches a provider or
``backend/stock_backtest.db``.
"""

from __future__ import annotations

import multiprocessing
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Event, Thread

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import sessionmaker

from app.agent_runtime.paper import ledger, matching, orders, service
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    ExecutionFacts,
    OrderIntent,
    QuoteEvidence,
    QuoteQualification,
    SecurityRules,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import PaperLedgerBusy, PaperModeConflict
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.locking import paper_mutation_lock
from app.agent_runtime.paper.risk_settings import save_risk_setting
from app.config import settings as app_settings
from app.domain.risk import RiskLimits
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderEvent,
    PaperOrderReservation,
    PaperPosition,
    PaperQuoteEvidence,
    PaperRiskCheck,
)
from app.services.market_data import naive_utc

CODE = "sh.600000"
OTHER = "sh.600001"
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
    monkeypatch.setattr(app_settings, "PAPER_RISK_LIMITS", PERMISSIVE)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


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
        ledger_start_at=naive_utc(NOW - timedelta(days=30)),
    )
    db.add(row)
    db.commit()
    return row


def _save_stop(db: OrmSession, code: str, *, stop: str = "0.0500") -> None:
    save_risk_setting(
        db,
        code,
        Decimal(stop),
        expected_version=_settings_version(db),
        actor="setter",
        now=NOW,
    )


def _settings_version(db: OrmSession) -> int:
    return int(db.query(PaperAccount).one().risk_settings_version or 0)


def _quote(
    code: str = CODE,
    *,
    market_at: datetime | None = None,
    received_at: datetime | None = None,
    last: str = "10.0000",
    volume: int = 1_000_000,
) -> QuoteEvidence:
    market = market_at or (NOW - timedelta(seconds=3))
    received = received_at or (market + timedelta(seconds=2))
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal("10.0000"),
        volume_shares=volume,
        market_at=market,
        received_at=received,
        source_id=f"tencent:{code}:{market.isoformat()}:{volume}",
        vendor="tencent",
        fingerprint=f"fp-{code}-{market.isoformat()}-{volume}-{last}",
        status="ok",
        stale=False,
    )


def _rules(
    code: str = CODE, *, limit_up: str = "11.0000", limit_down: str = "9.0000"
) -> SecurityRules:
    return SecurityRules(
        stock_code=code,
        trade_date=TRADE_DATE,
        board="main_board",
        ordinary_equity=True,
        suspended=False,
        tick_size=Decimal("0.0100"),
        limit_up=Decimal(limit_up),
        limit_down=Decimal(limit_down),
        calendar_evidence_version="calendar-v1",
        security_status_version="security-v1",
        verified=True,
    )


def _facts(
    db: OrmSession,
    *,
    now: datetime = NOW,
    codes: tuple[str, ...] = (CODE,),
    quotes: dict[str, QuoteEvidence] | None = None,
    rules: dict[str, SecurityRules] | None = None,
) -> ExecutionFacts:
    account = read_account_facts(db, now=now)
    return ExecutionFacts(
        account_revision=account.revision,
        quotes=(
            quotes
            if quotes is not None
            else {code: _quote(code, market_at=now - timedelta(seconds=3), received_at=now - timedelta(seconds=1)) for code in codes}
        ),
        rules=(
            rules
            if rules is not None
            else {code: _rules(code) for code in codes}
        ),
        prior_volumes={code: 1_000_000 for code in codes},
        actions=CorporateActionBundle(),
        observed_at=now,
    )


def _seed_order(
    db: OrmSession,
    *,
    order_id: str = "ord-1",
    code: str = CODE,
    side: str = "buy",
    quantity: int = 100,
    limit_price: str = "10.0000",
    activated_at: datetime = NOW - timedelta(seconds=5),
    with_authorization: bool = True,
    reserve: bool = True,
) -> PaperOrder:
    order = PaperOrder(
        order_id=order_id,
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=code,
        side=side,
        quantity=quantity,
        limit_price=Decimal(limit_price),
        status="open",
        activated_at=naive_utc(activated_at),
        expires_at=naive_utc(NOW + timedelta(hours=5)),
        trade_date=TRADE_DATE.isoformat(),
    )
    db.add(order)
    db.flush()
    if with_authorization:
        intent = OrderIntent(code, side, quantity, Decimal(limit_price))
        db.add(
            PaperOrderAuthorization(
                order_id=order.order_id,
                authenticated_by="user",
                authorized_at=naive_utc(activated_at),
                params_fingerprint=economic_fingerprint(intent),
                source="manual",
                expires_at=naive_utc(NOW + timedelta(hours=5)),
                status="active",
            )
        )
        db.flush()
    if reserve:
        ledger.reserve_order(db, order, now=NOW)
    db.commit()
    return order


def _advanced(quote: QuoteEvidence) -> QuoteQualification:
    return QuoteQualification(kind="advance", quote=quote)


def _cycle(
    db: OrmSession,
    *,
    now: datetime = NOW,
    facts: ExecutionFacts | None = None,
    qualifications: dict[str, QuoteQualification] | None = None,
):
    return matching.run_intraday_matching_cycle(
        db,
        facts=facts or _facts(db, now=now),
        qualifications=qualifications
        if qualifications is not None
        else {CODE: _advanced(_quote(CODE, market_at=now - timedelta(seconds=3), received_at=now - timedelta(seconds=1)))},
        now=now,
    )


# ---------------------------------------------------------------------------
# Step 1: a new qualifying snapshot fills once at the snapshot last price
# ---------------------------------------------------------------------------


def test_new_qualifying_snapshot_fills_at_last_price_once(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    intent = OrderIntent(CODE, "buy", 100, Decimal("10.0000"))
    seed_quote = _quote(
        CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1)
    )
    seed_facts = _facts(db, quotes={CODE: seed_quote}, rules={CODE: _rules()})
    preview = orders.preview_manual_order(
        db, intent, actor="alice", facts=seed_facts, now=NOW
    )
    assert preview.risk["allowed"] is True, preview.risk
    view = orders.confirm_manual_order(
        db,
        intent,
        preview_id=preview.preview_id,
        idempotency_key="match-1",
        actor="alice",
        facts=seed_facts,
        now=NOW,
    )
    order_id = view.order_id

    baseline_now = NOW + timedelta(seconds=3)
    baseline = _quote(
        CODE,
        market_at=NOW + timedelta(seconds=1),
        received_at=NOW + timedelta(seconds=2),
        last="10.0000",
        volume=1_000_000,
    )
    first = _cycle(
        db,
        now=baseline_now,
        facts=_facts(db, now=baseline_now, quotes={CODE: baseline}),
        qualifications={CODE: QuoteQualification(kind="baseline", quote=baseline)},
    )
    assert first.filled == 0
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrder).filter_by(order_id=order_id).one().status == "open"

    fill_now = NOW + timedelta(seconds=6)
    advance = _quote(
        CODE,
        market_at=NOW + timedelta(seconds=4),
        received_at=NOW + timedelta(seconds=5),
        last="9.9000",
        volume=1_200_000,
    )
    second = _cycle(
        db,
        now=fill_now,
        facts=_facts(db, now=fill_now, quotes={CODE: advance}),
        qualifications={CODE: _advanced(advance)},
    )
    assert second.filled == 1
    assert db.query(PaperFill).count() == 1

    db.expire_all()
    fill = db.query(PaperFill).one()
    assert fill.price == Decimal("9.9000")
    assert fill.quantity == 100
    assert db.query(PaperOrder).one().status == "filled"
    assert db.query(PaperOrderAuthorization).one().status == "consumed"
    assert db.query(PaperOrderReservation).filter_by(status="active").count() == 0
    assert db.query(PaperAccount).one().cash == Decimal("999004.9901")
    check = db.query(PaperRiskCheck).filter_by(stage="pre_fill").one()
    assert check.allowed is True
    assert check.input_json["matching_model"] == "snapshot-limit-v1"
    assert fill.risk_check_id == check.id

    again = _cycle(
        db,
        now=fill_now + timedelta(seconds=1),
        facts=_facts(db, now=fill_now + timedelta(seconds=1), quotes={CODE: advance}),
        qualifications={CODE: _advanced(advance)},
    )
    assert again.filled == 0
    assert db.query(PaperFill).count() == 1


# ---------------------------------------------------------------------------
# Step 1: duplicate/out-of-order/pre-activation snapshots never match
# ---------------------------------------------------------------------------


def test_ineligible_quotes_leave_order_open(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    _seed_order(db, activated_at=NOW - timedelta(seconds=5))

    duplicate = _quote(
        CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1)
    )
    for qualification in (
        QuoteQualification(kind="skip", quote=duplicate, reason="duplicate_quote"),
        QuoteQualification(kind="skip", quote=duplicate, reason="out_of_order"),
        QuoteQualification(kind="reset", quote=duplicate, reason="volume_regression"),
    ):
        summary = _cycle(
            db,
            facts=_facts(db, quotes={CODE: duplicate}),
            qualifications={CODE: qualification},
        )
        assert summary.filled == 0
        db.expire_all()
        assert db.query(PaperOrder).one().status == "open"
        assert db.query(PaperFill).count() == 0
        assert db.query(PaperOrderReservation).one().status == "active"

    # The snapshot arrived before activation: tolerated clock skew must not
    # turn a pre-order quote into a fill.
    early = _quote(
        CODE,
        market_at=NOW - timedelta(seconds=7),
        received_at=NOW - timedelta(seconds=6),
        volume=1_100_000,
    )
    summary = _cycle(
        db,
        now=NOW + timedelta(seconds=1),
        facts=_facts(db, now=NOW + timedelta(seconds=1), quotes={CODE: early}),
        qualifications={CODE: _advanced(early)},
    )
    assert summary.filled == 0
    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert any("received_before_activation" in reason for reason in summary.reasons)


def test_sell_uses_explicit_t_plus_one_availability(paper_db):
    db = paper_db
    _account(db)
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=200,
            pending_quantity=0,
            avg_cost=Decimal("9.0000"),
            total_cost=Decimal("1800.0000"),
        )
    )
    db.commit()
    _seed_order(db, side="sell", limit_price="10.0000", activated_at=NOW - timedelta(seconds=5))
    quote = _quote(
        CODE,
        market_at=NOW - timedelta(seconds=3),
        received_at=NOW - timedelta(seconds=1),
        last="10.1000",
        volume=1_200_000,
    )

    summary = _cycle(
        db, facts=_facts(db, quotes={CODE: quote}), qualifications={CODE: _advanced(quote)}
    )

    assert summary.filled == 1
    db.expire_all()
    fill = db.query(PaperFill).one()
    assert fill.price == Decimal("10.1000")
    assert db.query(PaperPosition).one().quantity == 100


# ---------------------------------------------------------------------------
# Step 1/4: temporary evidence waits, complete evidence + new hard risk cancels
# ---------------------------------------------------------------------------


def test_missing_evidence_waits_but_new_hard_risk_cancels(paper_db):
    db = paper_db
    account = _account(db)
    _save_stop(db, CODE)
    _seed_order(db)

    # No quote for the security: keep the order open, do not freeze forever.
    missing_quote = _cycle(
        db, facts=_facts(db, quotes={}, rules={CODE: _rules()}), qualifications={}
    )
    assert missing_quote.filled == 0
    assert missing_quote.cancelled == 0
    assert db.query(PaperOrder).one().status == "open"

    # Quote present but verified rules missing: still only a temporary gap.
    quote = _quote(CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1))
    missing_rules = _cycle(
        db,
        facts=_facts(db, quotes={CODE: quote}, rules={}),
        qualifications={CODE: _advanced(quote)},
    )
    assert missing_rules.filled == 0
    assert missing_rules.cancelled == 0
    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert db.query(PaperOrderReservation).one().status == "active"

    # A new account fact makes the whole frozen amount unaffordable: with
    # complete evidence this is a hard violation, so cancel and explain.
    account = db.query(PaperAccount).one()
    account.cash = Decimal("0.0000")
    account.revision = int(account.revision or 0) + 1
    db.commit()

    later = NOW + timedelta(seconds=4)
    quote = _quote(CODE, market_at=NOW + timedelta(seconds=2), received_at=NOW + timedelta(seconds=3), last="9.9000")
    summary = _cycle(
        db,
        now=later,
        facts=_facts(db, now=later, quotes={CODE: quote}, rules={CODE: _rules()}),
        qualifications={CODE: _advanced(quote)},
    )
    assert summary.cancelled == 1
    assert summary.filled == 0

    db.expire_all()
    order = db.query(PaperOrder).one()
    assert order.status == "cancelled"
    assert order.trigger_note == "risk_blocked:insufficient_cash"
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrderAuthorization).one().status == "revoked"
    assert db.query(PaperOrderReservation).one().status == "released"
    check = db.query(PaperRiskCheck).filter_by(stage="pre_fill").one()
    assert check.allowed is False
    assert check.reason_code == "insufficient_cash"
    account = db.query(PaperAccount).one()
    assert account.engine_status_json["last_risk_block"]["reason"] == "insufficient_cash"
    assert account.engine_status_json["last_risk_block"]["order_id"] == order.order_id
    assert any("risk_blocked:insufficient_cash" in reason for reason in summary.reasons)


def test_hard_risk_block_keeps_an_approved_humans_decision(paper_db):
    from app.models.agent_runtime import AgentRun, ApprovalRecord

    db = paper_db
    account = _account(db)
    _save_stop(db, CODE)
    _save_stop(db, OTHER)
    db.add(AgentRun(run_id="run-risk", objective="risk blocked approvals"))
    db.commit()
    approved_order = _seed_order(db, order_id="ord-approved", code=CODE)
    pending_order = _seed_order(db, order_id="ord-pending", code=OTHER)
    decided_at = naive_utc(NOW - timedelta(seconds=30))
    approved = ApprovalRecord(
        run_id="run-risk",
        action="paper.order",
        summary="approved then blocked",
        status="approved",
        decided_by="alice",
        decided_at=decided_at,
    )
    pending = ApprovalRecord(
        run_id="run-risk",
        action="paper.order",
        summary="pending then blocked",
        status="pending",
    )
    db.add_all([approved, pending])
    db.flush()
    approved_order.approval_id = approved.id
    pending_order.approval_id = pending.id
    db.commit()

    account = db.query(PaperAccount).one()
    account.cash = Decimal("0.0000")
    account.revision = int(account.revision or 0) + 1
    db.commit()

    later = NOW + timedelta(seconds=4)
    quote = _quote(
        CODE,
        market_at=NOW + timedelta(seconds=2),
        received_at=NOW + timedelta(seconds=3),
        last="9.9000",
    )
    other_quote = _quote(
        OTHER,
        market_at=NOW + timedelta(seconds=2),
        received_at=NOW + timedelta(seconds=3),
        last="9.9000",
    )
    summary = _cycle(
        db,
        now=later,
        facts=_facts(
            db,
            now=later,
            codes=(CODE, OTHER),
            quotes={CODE: quote, OTHER: other_quote},
            rules={CODE: _rules(CODE), OTHER: _rules(OTHER)},
        ),
        qualifications={
            CODE: _advanced(quote),
            OTHER: _advanced(other_quote),
        },
    )
    assert summary.cancelled == 2

    db.expire_all()
    blocked_approved = db.get(ApprovalRecord, approved.id)
    assert blocked_approved.status == "expired"
    # The human authorizer survives the engine's risk termination.
    assert blocked_approved.decided_by == "alice"
    assert blocked_approved.decided_at == decided_at
    blocked_pending = db.get(ApprovalRecord, pending.id)
    assert blocked_pending.status == "expired"
    # A card that was never decided records the engine that terminated it.
    assert blocked_pending.decided_by == matching.MATCHING_ACTOR
    assert blocked_pending.decided_at == naive_utc(later)


# ---------------------------------------------------------------------------
# Step 1/4: cancellation and matching can only produce one terminal outcome
# ---------------------------------------------------------------------------


def test_cancel_fill_race_has_one_terminal_outcome(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    seeded = _seed_order(db, activated_at=NOW - timedelta(seconds=5))
    order_id = seeded.order_id
    engine = db.get_bind()
    barrier = Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def cancel_worker() -> None:
        session = OrmSession(bind=engine, autoflush=False)
        try:
            barrier.wait(timeout=5)
            try:
                view = orders.cancel_paper_order(
                    session, order_id, actor="user", run_id=None, now=NOW
                )
                outcomes.append(("cancelled", view.status))
            except PaperLedgerBusy as exc:
                outcomes.append(("cancel_busy", str(exc)))
            except Exception as exc:  # filled order conflicts are expected
                outcomes.append(("cancel_rejected", exc))
        finally:
            session.close()

    def match_worker() -> None:
        session = OrmSession(bind=engine, autoflush=False)
        try:
            barrier.wait(timeout=5)
            quote = _quote(CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1))
            try:
                summary = matching.run_intraday_matching_cycle(
                    session,
                    facts=_facts(session, quotes={CODE: quote}, rules={CODE: _rules()}),
                    qualifications={CODE: _advanced(quote)},
                    now=NOW,
                )
                outcomes.append(("matched", summary.filled))
            except PaperLedgerBusy as exc:
                outcomes.append(("match_busy", str(exc)))
        finally:
            session.close()

    workers = [Thread(target=cancel_worker), Thread(target=match_worker)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=15)
    assert not any(worker.is_alive() for worker in workers), outcomes

    db.expire_all()
    order = db.query(PaperOrder).one()
    assert order.status in ("filled", "cancelled"), outcomes
    terminal_events = (
        db.query(PaperOrderEvent)
        .filter(
            PaperOrderEvent.order_id == order_id,
            PaperOrderEvent.event_type.in_(("filled", "cancelled")),
        )
        .all()
    )
    assert len(terminal_events) == 1, outcomes
    if order.status == "filled":
        assert db.query(PaperFill).count() == 1
        assert terminal_events[0].event_type == "filled"
        assert db.query(PaperOrderReservation).one().status == "released"
        assert db.query(PaperOrderAuthorization).one().status == "consumed"
    else:
        assert db.query(PaperFill).count() == 0
        assert terminal_events[0].event_type == "cancelled"
        assert db.query(PaperOrderAuthorization).one().status == "revoked"
        assert db.query(PaperOrderReservation).one().status == "released"


# ---------------------------------------------------------------------------
# Step 4: lock waiting must recheck quote age at execution time
# ---------------------------------------------------------------------------


def test_lock_wait_rechecks_quote_age(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    _seed_order(db, activated_at=NOW - timedelta(seconds=5))
    quote = _quote(
        CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1)
    )
    lock_session = OrmSession(bind=db.get_bind(), autoflush=False)
    held = Event()
    waiter_ready = Event()
    release = Event()
    outcomes: list[object] = []

    def hold_lock() -> None:
        with paper_mutation_lock(lock_session):
            held.set()
            release.wait(timeout=5)

    def matching_waiter() -> None:
        session = OrmSession(bind=db.get_bind(), autoflush=False)
        try:
            waiter_ready.set()
            # The cycle is judged at the moment it actually gets the ledger, not
            # at the time the qualification was produced.
            outcomes.append(_cycle_after_wait(session, NOW + timedelta(seconds=12), quote))
        finally:
            session.close()

    holder = Thread(target=hold_lock)
    holder.start()
    assert held.wait(timeout=5)
    waiter = Thread(target=matching_waiter)
    try:
        waiter.start()
        assert waiter_ready.wait(timeout=5)
        # Let the waiter reach the lock while it is still held.
        time.sleep(0.05)
        release.set()
        holder.join(timeout=5)
        waiter.join(timeout=10)
        assert not waiter.is_alive()
    finally:
        release.set()
        holder.join(timeout=5)
        lock_session.close()

    summary = outcomes[0]
    assert summary.filled == 0
    assert any("quote_age_out_of_bounds" in reason for reason in summary.reasons)
    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert db.query(PaperFill).count() == 0


def _cycle_after_wait(db: OrmSession, now: datetime, quote: QuoteEvidence):
    # facts are freshly observed at ``now`` but the quote itself is old.
    facts = _facts(db, now=now, quotes={CODE: quote}, rules={CODE: _rules()})
    return matching.run_intraday_matching_cycle(
        db, facts=facts, qualifications={CODE: _advanced(quote)}, now=now
    )


# ---------------------------------------------------------------------------
# Step 4: independent processes cannot double-fill (file SQLite)
# ---------------------------------------------------------------------------


def _child_cycle(db_path: str) -> dict:
    """Runs in an independent process; must stay importable by name."""
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30}
    )

    @event.listens_for(engine, "connect")
    def _fk(_connection, _record):  # pragma: no cover - pragma plumbing
        cursor = _connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        now = datetime.fromisoformat(_NOW_ISO)
        quote = _quote(
            CODE, market_at=now - timedelta(seconds=3), received_at=now - timedelta(seconds=1)
        )
        account = read_account_facts(session, now=now)
        facts = ExecutionFacts(
            account_revision=account.revision,
            quotes={CODE: quote},
            rules={CODE: _rules()},
            prior_volumes={CODE: 1_000_000},
            actions=CorporateActionBundle(),
            observed_at=now,
        )
        summary = matching.run_intraday_matching_cycle(
            session,
            facts=facts,
            qualifications={CODE: QuoteQualification(kind="advance", quote=quote)},
            now=now,
        )
        return {"outcome": "filled" if summary.filled else "none", "filled": summary.filled}
    except PaperLedgerBusy:
        return {"outcome": "busy", "filled": 0}
    except Exception as exc:  # pragma: no cover - diagnostic payload
        return {"outcome": "error", "filled": 0, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        session.close()
        engine.dispose()


_NOW_ISO = NOW.isoformat()


def test_two_processes_cannot_double_fill(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    _seed_order(db, activated_at=NOW - timedelta(seconds=5))
    # Commit and release any parent-side transaction before the children open
    # their own connections to the same file.
    db.commit()
    db_path = str(db.get_bind().url.database)
    assert Path(db_path).exists()

    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    processes = [
        context.Process(target=_process_worker, args=(db_path, queue))
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=60)
        assert not any(process.is_alive() for process in processes)
        results = [queue.get(timeout=10) for _ in processes]
    finally:
        for process in processes:
            if process.is_alive():  # pragma: no cover - defensive cleanup
                process.terminate()
                process.join(timeout=5)
        queue.close()

    assert not any(result["outcome"] == "error" for result in results), results
    assert sum(result["filled"] for result in results) == 1, results
    db.expire_all()
    assert db.query(PaperFill).count() == 1
    assert db.query(PaperOrder).one().status == "filled"
    assert db.query(PaperOrderAuthorization).one().status == "consumed"


def _process_worker(db_path: str, queue) -> None:
    queue.put(_child_cycle(db_path))


# ---------------------------------------------------------------------------
# Step 4: no authorization means no fill; mid-transaction failure rolls back
# ---------------------------------------------------------------------------


def test_no_authorization_never_fills(paper_db):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    _seed_order(db, with_authorization=False)
    quote = _quote(CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1))

    summary = _cycle(db, facts=_facts(db, quotes={CODE: quote}), qualifications={CODE: _advanced(quote)})

    assert summary.filled == 0
    assert summary.skipped == 1
    assert any("authorization_missing" in reason for reason in summary.reasons)
    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrderReservation).one().status == "active"
    assert db.query(PaperAccount).one().cash == Decimal("1000000.0000")


def test_failure_between_cash_and_fill_rolls_back(paper_db, monkeypatch):
    db = paper_db
    account = _account(db)
    _save_stop(db, CODE)
    seeded = _seed_order(db, activated_at=NOW - timedelta(seconds=5))
    baseline_cash = account.cash
    baseline_revision = db.query(PaperAccount).one().revision
    baseline_events = db.query(PaperOrderEvent).count()
    quote = _quote(CODE, market_at=NOW - timedelta(seconds=3), received_at=NOW - timedelta(seconds=1))

    original = ledger.record_fill

    def fail_after_cash(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected failure after cash before commit")

    monkeypatch.setattr(ledger, "record_fill", fail_after_cash)
    with pytest.raises(RuntimeError, match="before commit"):
        _cycle(db, facts=_facts(db, quotes={CODE: quote}), qualifications={CODE: _advanced(quote)})

    with OrmSession(db.get_bind()) as fresh:
        assert fresh.query(PaperOrder).filter_by(order_id=seeded.order_id).one().status == "open"
        assert fresh.query(PaperFill).count() == 0
        assert fresh.query(PaperCashEvent).count() == 0
        # Only the seeded activation event exists; the fill unit of work left
        # no fill/authorization/freeze/risk event behind.
        assert fresh.query(PaperOrderEvent).count() == baseline_events
        assert fresh.query(PaperRiskCheck).count() == 0
        assert fresh.query(PaperQuoteEvidence).count() == 0
        assert fresh.query(PaperOrderAuthorization).one().status == "active"
        assert fresh.query(PaperOrderReservation).one().status == "active"
        restored = fresh.query(PaperAccount).one()
        assert restored.cash == baseline_cash
        assert restored.revision == baseline_revision


# ---------------------------------------------------------------------------
# Step 4: the next order is re-evaluated against the updated account
# ---------------------------------------------------------------------------


def test_full_risk_recheck_uses_latest_account_after_previous_fill(paper_db, monkeypatch):
    monkeypatch.setattr(
        app_settings,
        "PAPER_RISK_LIMITS",
        RiskLimits(
            max_single_weight=1,
            max_gross_weight=0.4,
            minimum_cash_weight=0,
            max_position_loss=1,
            max_portfolio_loss=1,
            max_participation=1,
        ),
    )
    db = paper_db
    _account(db, cash="10000.0000")
    _save_stop(db, CODE)
    _save_stop(db, OTHER)
    _seed_order(db, order_id="ord-a", code=CODE, limit_price="20.0000", activated_at=NOW - timedelta(seconds=6))
    _seed_order(db, order_id="ord-b", code=OTHER, limit_price="20.0000", activated_at=NOW - timedelta(seconds=5))

    quotes = {
        code: _quote(
            code,
            market_at=NOW - timedelta(seconds=3),
            received_at=NOW - timedelta(seconds=1),
            last="20.0000",
        )
        for code in (CODE, OTHER)
    }
    rules = {
        code: _rules(code, limit_up="22.0000", limit_down="18.0000")
        for code in (CODE, OTHER)
    }
    qualifications = {code: _advanced(quote) for code, quote in quotes.items()}
    summary = _cycle(
        db,
        facts=_facts(db, codes=(CODE, OTHER), quotes=quotes, rules=rules),
        qualifications=qualifications,
    )

    assert summary.filled == 1
    assert summary.cancelled == 1
    db.expire_all()
    first = db.query(PaperOrder).filter_by(order_id="ord-a").one()
    second = db.query(PaperOrder).filter_by(order_id="ord-b").one()
    assert first.status == "filled"
    assert second.status == "cancelled"
    assert second.trigger_note == "risk_blocked:gross_exposure_limit"
    assert db.query(PaperFill).filter_by(order_id="ord-b").count() == 0
    reservation = db.query(PaperOrderReservation).filter_by(order_id="ord-b").one()
    assert reservation.status == "released"
    check = (
        db.query(PaperRiskCheck)
        .filter_by(order_id="ord-b", stage="pre_fill")
        .order_by(PaperRiskCheck.id.desc())
        .first()
    )
    assert check is not None and check.allowed is False
    assert check.reason_code == "gross_exposure_limit"


# ---------------------------------------------------------------------------
# Step 4: the legacy daily entry never runs intraday orders at daily prices
# ---------------------------------------------------------------------------


def test_daily_entry_rejects_intraday_account_without_daily_prices(paper_db):
    db = paper_db
    _account(db)
    db.add(
        PaperOrder(
            order_id="daily-approved",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            order_type="limit",
            stock_code=CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="approved",
            target_trade_date=TRADE_DATE.isoformat(),
        )
    )
    db.commit()

    with pytest.raises(PaperModeConflict):
        service.run_matching_cycle(db)

    db.expire_all()
    assert db.query(PaperOrder).filter_by(order_id="daily-approved").one().status == "approved"
    assert db.query(PaperFill).count() == 0


def test_matching_summary_type_is_distinct_from_the_domain_model():
    """The internal dataclass and ``domain.paper.CycleSummary`` are not aliases."""

    from app.agent_runtime.paper import matching
    from app.domain.paper import CycleSummary as DomainCycleSummary

    assert not hasattr(matching, "CycleSummary")
    assert matching.MatchingCycleSummary is not DomainCycleSummary
    summary = matching.MatchingCycleSummary(processed=2, filled=1)
    assert (summary.processed, summary.filled) == (2, 1)


# ---------------------------------------------------------------------------
# Cleanup: temporary risk waits and explicit sell availability accounting
# ---------------------------------------------------------------------------


def test_temporary_risk_reason_keeps_the_order_frozen_and_open(
    paper_db, monkeypatch
):
    db = paper_db
    _account(db)
    _save_stop(db, CODE)
    _seed_order(db)

    from app.agent_runtime.paper.contracts import RiskDecision

    monkeypatch.setattr(
        matching,
        "evaluate_intraday_risk",
        lambda *_args, **_kwargs: RiskDecision(
            allowed=False, reason_code="stale_account_facts"
        ),
    )
    quote = _quote(
        CODE,
        market_at=NOW - timedelta(seconds=3),
        received_at=NOW - timedelta(seconds=1),
        last="9.9000",
        volume=1_200_000,
    )
    summary = _cycle(
        db,
        facts=_facts(db, quotes={CODE: quote}),
        qualifications={CODE: _advanced(quote)},
    )
    assert summary.filled == 0
    assert summary.cancelled == 0
    assert any(
        "risk_wait:stale_account_facts" in reason for reason in summary.reasons
    ), summary.reasons

    db.expire_all()
    assert db.query(PaperOrder).one().status == "open"
    assert db.query(PaperOrderReservation).one().status == "active"
    # Waiting must not grow the evidence tables on every polling round.
    assert db.query(PaperRiskCheck).filter_by(stage="pre_fill").count() == 0


def test_available_to_sell_deducts_same_day_buys_and_other_freezes():
    from app.agent_runtime.paper.contracts import AccountFacts, HoldingFacts

    account = AccountFacts(
        account_id="default",
        revision=0,
        cash=Decimal("100000.0000"),
        initial_cash=Decimal("100000.0000"),
        receivable=Decimal("0.0000"),
        listed_positions={
            CODE: HoldingFacts(
                listed_quantity=500,
                pending_quantity=0,
                total_cost=Decimal("5000.0000"),
                avg_cost=Decimal("10.0000"),
            )
        },
        bought_today={CODE: 100},
        active_share_reservations={
            "ord-a": (CODE, 150),
            "ord-b": (CODE, 50),
            "ord-other": (OTHER, 999),
        },
    )

    # 500 listed - 100 bought today - other freezes; the order's own freeze is
    # excluded, and a freeze of another security never reduces this one.
    assert matching._available_to_sell(account, CODE, "ord-a") == 350
    assert matching._available_to_sell(account, CODE, "ord-b") == 250
    assert matching._available_to_sell(account, CODE, "ord-c") == 200
    assert matching._available_to_sell(account, OTHER, "ord-c") == 0
