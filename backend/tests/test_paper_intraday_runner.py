"""Task 9: single background engine, mode/pause control, expiry and recovery.

Every test uses the isolated temporary SQLite database from ``paper_db``, a
controlled clock and injected execution facts.  Nothing here sleeps for a
real trading session or touches a market-data provider.  Processes started by
the leader-election and lock tests are always stopped in ``finally`` blocks.
"""

from __future__ import annotations

import multiprocessing
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from threading import Event, Lock, Thread
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, event as sa_event
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm import sessionmaker

from app.agent_runtime.paper import control, matching, orders
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    CorporateActionTerms,
    ExecutionFacts,
    QuoteEvidence,
    QuoteQualification,
    SecurityRules,
)
from app.agent_runtime.paper.errors import (
    PaperCorporateActionUnresolved,
    PaperLedgerBusy,
    PaperModeConflict,
)
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.locking import paper_mutation_lock
from app.agent_runtime.paper.soak import PaperSoakRunner
from app.config import settings as app_settings
from app.domain.risk import RiskLimits
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderReservation,
)
from app.services.market_data import naive_utc

SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = "sh.600000"
OTHER = "sh.600001"
THIRD = "sh.600002"
TODAY = date(2026, 11, 17)
YESTERDAY = date(2026, 11, 16)
RECORD = date(2026, 11, 10)
EX_DATE = date(2026, 11, 11)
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
# deterministic clock / facts helpers
# ---------------------------------------------------------------------------


class Clock:
    """A settable aware-UTC clock shared by the runner and assertions."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Clock requires an aware datetime")
        self.now = value
        return self.now


def _close(day: date) -> datetime:
    """15:00 Asia/Shanghai expressed as aware UTC."""

    return datetime.combine(day, wall_time(15, 0), tzinfo=SHANGHAI).astimezone(
        timezone.utc
    )


def _account(
    db: OrmSession,
    *,
    mode: str = "intraday_snapshot",
    paused: bool = False,
    cash: str = "1000000.0000",
) -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal(cash),
        initial_cash=Decimal("1000000.0000"),
        execution_mode=mode,
        paused=paused,
        revision=0,
        ledger_seq=0,
        risk_settings_version=0,
        ledger_start_at=naive_utc(NOW - timedelta(days=30)),
    )
    db.add(row)
    db.commit()
    return row


def _quote(
    code: str,
    *,
    now: datetime = NOW,
    volume: int = 1_000_000,
    last: str = "9.9000",
) -> QuoteEvidence:
    market = now - timedelta(seconds=3)
    received = now - timedelta(seconds=1)
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal("10.0000"),
        volume_shares=volume,
        market_at=market,
        received_at=received,
        source_id=f"fixture:{code}:{market.isoformat()}:{volume}",
        vendor="fixture",
        fingerprint=f"fp-{code}-{market.isoformat()}-{volume}-{last}",
        status="ok",
        stale=False,
    )


def _rules(code: str) -> SecurityRules:
    return SecurityRules(
        stock_code=code,
        trade_date=TODAY,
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
    *,
    now: datetime = NOW,
    codes: set[str] | tuple[str, ...] = (CODE,),
    actions: CorporateActionBundle | None = None,
    volume: int = 1_000_000,
    last: str = "9.9000",
) -> ExecutionFacts:
    account = read_account_facts(db, now=now)
    ordered = sorted(codes)
    return ExecutionFacts(
        account_revision=account.revision,
        quotes={code: _quote(code, now=now, volume=volume, last=last) for code in ordered},
        rules={code: _rules(code) for code in ordered},
        prior_volumes={code: 1_000_000 for code in ordered},
        actions=actions or CorporateActionBundle(),
        observed_at=now,
    )


def _runner(db: OrmSession, clock, loader, **kwargs) -> PaperSoakRunner:
    factory = sessionmaker(
        bind=db.bind, autoflush=False, expire_on_commit=False
    )
    return PaperSoakRunner(
        intraday_interval_s=0.01,
        session_factory=factory,
        clock=clock,
        facts_loader=loader,
        **kwargs,
    )


def _approval(
    db: OrmSession,
    *,
    status: str = "approved",
    expires_at: datetime | None = None,
    run_id: str = "run-runner",
) -> ApprovalRecord:
    if db.query(AgentRun).filter_by(run_id=run_id).first() is None:
        db.add(AgentRun(run_id=run_id, objective="task 9 runner"))
        db.flush()
    row = ApprovalRecord(
        run_id=run_id,
        action="paper.order",
        summary="task 9 fixture",
        status=status,
        expires_at=naive_utc(expires_at) if expires_at is not None else None,
    )
    db.add(row)
    db.commit()
    return row


def _authorization(
    order: PaperOrder, *, expires_at: datetime | None = None
) -> PaperOrderAuthorization:
    intent = matching._order_intent(order)
    from app.agent_runtime.paper.contracts import economic_fingerprint

    return PaperOrderAuthorization(
        order_id=order.order_id,
        authenticated_by="user",
        authorized_at=order.activated_at or naive_utc(NOW - timedelta(minutes=5)),
        params_fingerprint=economic_fingerprint(intent),
        source="manual",
        expires_at=naive_utc(expires_at) if expires_at is not None else None,
        status="active",
    )


def _seed_order(
    db: OrmSession,
    *,
    order_id: str,
    code: str = CODE,
    status: str = "open",
    trade_date: date | None = TODAY,
    activated_at: datetime | None = NOW - timedelta(minutes=5),
    expires_at: datetime | None = None,
    approval: ApprovalRecord | None = None,
    authorization: bool = True,
    reserve: bool = False,
    side: str = "buy",
    limit_price: str = "10.0000",
    created_at: datetime | None = None,
) -> PaperOrder:
    order = PaperOrder(
        order_id=order_id,
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=code,
        side=side,
        quantity=100,
        limit_price=Decimal(limit_price),
        status=status,
        activated_at=naive_utc(activated_at) if activated_at is not None else None,
        expires_at=naive_utc(expires_at) if expires_at is not None else None,
        trade_date=trade_date.isoformat() if trade_date is not None else None,
        approval_id=approval.id if approval is not None else None,
        created_at=naive_utc(created_at) if created_at is not None else None,
    )
    db.add(order)
    db.flush()
    if authorization:
        db.add(_authorization(order, expires_at=expires_at))
        db.flush()
    if reserve:
        from app.agent_runtime.paper.ledger import reserve_order

        reserve_order(db, order, now=NOW)
    db.commit()
    db.refresh(order)
    return order


def _store_due_dividend(db: OrmSession, account: PaperAccount) -> CorporateActionBundle:
    """Book a dividend through the ex-date so only the pay stage is due."""

    business_key = "task9-dividend-1"
    entitlement = PaperCorporateEntitlement(
        business_key=business_key,
        stock_code=CODE,
        action_type="cash_dividend",
        record_date=RECORD,
        ex_date=EX_DATE,
        pay_date=TODAY,
        listing_date=None,
        cash_per_share=Decimal("0.1000"),
        bonus_ratio=Decimal("0.0000"),
        eligible_quantity=100,
        receivable_cash=Decimal("10.0000"),
        pending_shares=0,
        tax_rate=Decimal("0.0000"),
        implemented=True,
        status="ex_date_receivable",
        source_id="fixture:dividend",
        vendor="fixture",
        terms_checksum="checksum-task9-dividend",
    )
    db.add(entitlement)
    db.flush()
    db.add_all(
        [
            PaperCorporateActionEvent(
                account_id=account.account_id,
                business_key=business_key,
                stage="entitlement",
                ledger_seq=1,
                effective_date=RECORD,
                recorded_at=naive_utc(NOW - timedelta(days=7)),
                cash_amount=Decimal("0.0000"),
                shares_delta=0,
            ),
            PaperCorporateActionEvent(
                account_id=account.account_id,
                business_key=business_key,
                stage="ex_date_receivable",
                ledger_seq=2,
                effective_date=EX_DATE,
                recorded_at=naive_utc(NOW - timedelta(days=6)),
                cash_amount=Decimal("10.0000"),
                shares_delta=0,
            ),
        ]
    )
    account.ledger_seq = 2
    db.commit()

    term = CorporateActionTerms(
        stock_code=CODE,
        business_key=business_key,
        action_type="cash_dividend",
        record_date=RECORD,
        ex_date=EX_DATE,
        pay_date=TODAY,
        listing_date=None,
        cash_per_share=Decimal("0.1000"),
        bonus_ratio=Decimal("0.0000"),
        tax_rate=Decimal("0.0000"),
        implemented=True,
        source_id="fixture:dividend",
        vendor="fixture",
        checksum="checksum-task9-dividend",
    )
    return CorporateActionBundle(
        terms=(term,), covered=frozenset({CODE}), verified_empty=frozenset()
    )


def _unresolved_entitlement(db: OrmSession, *, business_key: str = "task9-unresolved") -> None:
    db.add(
        PaperCorporateEntitlement(
            business_key=business_key,
            stock_code=CODE,
            action_type="cash_dividend",
            record_date=RECORD,
            ex_date=EX_DATE,
            pay_date=None,
            listing_date=None,
            cash_per_share=Decimal("0.1000"),
            bonus_ratio=Decimal("0.0000"),
            eligible_quantity=100,
            receivable_cash=Decimal("0.0000"),
            pending_shares=0,
            tax_rate=Decimal("0.0000"),
            implemented=True,
            status="unresolved",
            source_id="fixture:unresolved",
            vendor="fixture",
            terms_checksum="checksum-unresolved",
            detail_json={"unresolved_reason": "terms_corrected_after_booking"},
        )
    )
    db.commit()


# ---------------------------------------------------------------------------
# multi-process helpers (spawn-safe, module level)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _WorkerConfig:
    db_path: str
    marker_path: str
    code: str
    now_iso: str


class _IsoClock:
    def __init__(self, value: str) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return datetime.fromisoformat(self.value)


def _append_marker(path: str, line: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())


class _MarkerFactsLoader:
    """Facts loader that records every fetch with the calling process id."""

    def __init__(self, config: _WorkerConfig) -> None:
        self.config = config

    def __call__(self, db, codes, *, now: datetime) -> ExecutionFacts:
        _append_marker(self.config.marker_path, f"fetch {os.getpid()}")
        account = read_account_facts(db, now=now)
        return ExecutionFacts(
            account_revision=account.revision,
            quotes={self.config.code: _quote(self.config.code, now=now)},
            rules={self.config.code: _rules(self.config.code)},
            prior_volumes={self.config.code: 1_000_000},
            actions=CorporateActionBundle(),
            observed_at=now,
        )


class _MarkerMatching:
    """Real matching cycle plus a per-process audit marker."""

    def __init__(self, config: _WorkerConfig) -> None:
        self.config = config

    def __call__(self, db, *, facts, qualifications, now, clock=None):
        _append_marker(self.config.marker_path, f"match {os.getpid()}")
        return matching.run_intraday_matching_cycle(
            db, facts=facts, qualifications=qualifications, now=now, clock=clock
        )


def _child_engine(db_path: str):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @sa_event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, _record):  # pragma: no cover - child process
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    return engine


def _runner_worker(config: _WorkerConfig, stop_event) -> None:
    engine = _child_engine(config.db_path)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    runner = PaperSoakRunner(
        interval_s=0.2,
        intraday_interval_s=0.2,
        session_factory=factory,
        clock=_IsoClock(config.now_iso),
        facts_loader=_MarkerFactsLoader(config),
        matching_cycle=_MarkerMatching(config),
    )
    runner.start()
    try:
        stop_event.wait(timeout=120)
    finally:
        runner.stop()
        engine.dispose()


def _hold_mutation_lock(db_path: str, ready, release) -> None:
    engine = _child_engine(db_path)
    session = sessionmaker(bind=engine)()
    try:
        with paper_mutation_lock(session):
            ready.set()
            release.wait(timeout=60)
    finally:
        session.close()
        engine.dispose()


def _marker_lines(path: Path) -> list[str]:
    try:
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line]
    except FileNotFoundError:
        return []


def _wait_until(predicate, *, timeout: float = 60.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# Step 1: one runner process, restart recovery, persistent pause
# ---------------------------------------------------------------------------


def test_two_processes_elect_one_runner(paper_db, tmp_path):
    db = paper_db
    _account(db)
    db.commit()
    db_path = str(db.bind.url.database)
    marker = tmp_path / "leader.log"
    config = _WorkerConfig(
        db_path=db_path,
        marker_path=str(marker),
        code=CODE,
        now_iso=NOW.isoformat(),
    )

    context = multiprocessing.get_context("spawn")
    stop_a, stop_b = context.Event(), context.Event()
    process_a = context.Process(target=_runner_worker, args=(config, stop_a))
    process_b = context.Process(target=_runner_worker, args=(config, stop_b))
    processes = [process_a, process_b]
    try:
        for process in processes:
            process.start()

        assert _wait_until(
            lambda: any(line.startswith("fetch ") for line in _marker_lines(marker))
        ), "no runner process fetched execution facts"
        leader_pid = int(
            next(
                line.split()[1]
                for line in _marker_lines(marker)
                if line.startswith("fetch ")
            )
        )
        leader = process_a if process_a.pid == leader_pid else process_b
        follower = process_b if leader is process_a else process_a

        # While the leader is alive the follower must not fetch or match.
        time.sleep(0.6)
        before_stop = _marker_lines(marker)
        assert before_stop, "leader produced no markers"
        assert {int(line.split()[1]) for line in before_stop} == {leader_pid}
        assert any(line.startswith("match ") for line in before_stop)

        leader_stop = stop_a if leader is process_a else stop_b
        leader_stop.set()
        leader.join(timeout=60)
        assert not leader.is_alive(), "leader did not stop and release its lock"

        assert _wait_until(
            lambda: any(
                line == f"fetch {follower.pid}" for line in _marker_lines(marker)
            )
        ), "the surviving process never took over the runner lock"
        assert _wait_until(
            lambda: any(
                line == f"match {follower.pid}" for line in _marker_lines(marker)
            )
        ), "the new leader never ran the matching cycle"
    finally:
        stop_a.set()
        stop_b.set()
        for process in processes:
            if process.is_alive():  # pragma: no cover - defensive cleanup
                process.terminate()
            process.join(timeout=10)
        assert not any(process.is_alive() for process in processes)


def test_restart_preserves_today_expires_yesterday_and_baselines(paper_db):
    db = paper_db
    _account(db)
    yesterday_approval = _approval(
        db, status="approved", expires_at=_close(YESTERDAY)
    )
    pending_approval = _approval(
        db, status="pending", expires_at=_close(YESTERDAY)
    )
    today_approval = _approval(db, status="approved", expires_at=_close(TODAY))

    yesterday = _seed_order(
        db,
        order_id="yesterday-open",
        code=CODE,
        trade_date=YESTERDAY,
        activated_at=NOW - timedelta(days=1),
        expires_at=_close(YESTERDAY),
        approval=yesterday_approval,
        reserve=True,
    )
    pending = _seed_order(
        db,
        order_id="yesterday-pending",
        code=OTHER,
        status="pending_approval",
        trade_date=None,
        activated_at=None,
        expires_at=_close(YESTERDAY),
        approval=pending_approval,
        authorization=False,
        created_at=NOW - timedelta(days=1),
    )
    today = _seed_order(
        db,
        order_id="today-open",
        code=THIRD,
        trade_date=TODAY,
        activated_at=NOW - timedelta(minutes=5),
        expires_at=_close(TODAY),
        approval=today_approval,
        reserve=True,
    )

    def loader(session, codes, *, now):
        # A volume that would be an advance if the restarted runner wrongly
        # reused a pre-restart baseline.
        return _facts(session, now=now, codes=set(codes), volume=3_000_000)

    runner = _runner(db, Clock(), loader)
    outcome = runner.run_once()
    assert outcome["leader"] is True

    db.expire_all()
    yesterday = db.query(PaperOrder).filter_by(order_id=yesterday.order_id).one()
    pending = db.query(PaperOrder).filter_by(order_id=pending.order_id).one()
    today = db.query(PaperOrder).filter_by(order_id=today.order_id).one()
    assert yesterday.status == "expired"
    assert pending.status == "expired"
    assert today.status == "open"
    assert db.query(PaperFill).count() == 0, "offline restart must not fabricate a fill"
    assert db.query(PaperOrderAuthorization).filter_by(order_id=yesterday.order_id).one().status == "expired"
    assert db.query(PaperOrderReservation).filter_by(order_id=yesterday.order_id).one().status == "released"
    assert db.query(PaperOrderReservation).filter_by(order_id=today.order_id).one().status == "active"
    assert db.query(ApprovalRecord).filter_by(id=yesterday_approval.id).one().status == "expired"
    assert db.query(ApprovalRecord).filter_by(id=pending_approval.id).one().status == "expired"
    assert db.query(ApprovalRecord).filter_by(id=today_approval.id).one().status == "approved"

    health = control.read_engine_health(db, now=NOW)
    assert health.leader is True
    # Yesterday's/pending orders expired in this round; only the still-open
    # security keeps its market time.
    assert set(health.market_times) == {THIRD}
    assert health.recovery_required is False


def test_pause_persists_but_allows_cancel_expiry_and_due_entitlement(paper_db):
    db = paper_db
    account = _account(db)
    yesterday = _seed_order(
        db,
        order_id="paused-yesterday",
        code=OTHER,
        trade_date=YESTERDAY,
        activated_at=NOW - timedelta(days=1),
        expires_at=_close(YESTERDAY),
        reserve=True,
    )
    today = _seed_order(
        db,
        order_id="paused-today",
        code=CODE,
        trade_date=TODAY,
        activated_at=NOW - timedelta(minutes=5),
        expires_at=_close(TODAY),
        reserve=True,
    )
    bundle = _store_due_dividend(db, account)
    paused = control.set_trading_state(db, True, actor="alice", now=NOW)
    assert paused.paused is True

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes), actions=bundle, volume=2_000_000)

    runner = _runner(db, Clock(), loader)
    runner.run_once()

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.paused is True, "a rebuilt runner must keep the paused state"
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrder).filter_by(order_id=yesterday.order_id).one().status == "expired"
    assert db.query(PaperOrder).filter_by(order_id=today.order_id).one().status == "open"
    assert account.cash == Decimal("1000010.0000"), "due dividend must settle while paused"
    dividend = db.query(PaperCashEvent).filter_by(event_type="dividend").one()
    assert dividend.amount == Decimal("10.0000")
    assert db.query(PaperCorporateEntitlement).one().receivable_cash == Decimal("0.0000")

    # Cancellation is still allowed while paused.
    view = orders.cancel_paper_order(
        db, today.order_id, actor="alice", run_id=None, now=NOW
    )
    assert view.status == "cancelled"
    db.expire_all()
    assert db.query(PaperOrderReservation).filter_by(order_id=today.order_id).one().status == "released"


def test_pause_does_not_bypass_company_blocker_on_resume(paper_db):
    db = paper_db
    _account(db)
    _unresolved_entitlement(db)
    _seed_order(
        db,
        order_id="blocked-order",
        code=CODE,
        trade_date=TODAY,
        activated_at=NOW - timedelta(minutes=5),
        expires_at=_close(TODAY),
        reserve=True,
    )

    control.set_trading_state(db, True, actor="alice", now=NOW)
    resumed = control.set_trading_state(db, False, actor="alice", now=NOW + timedelta(seconds=1))
    assert resumed.paused is False
    assert any(
        blocker.startswith("corporate_action_unresolved:")
        for blocker in resumed.blockers
    ), resumed.blockers

    clock = Clock()
    states = iter((1_000_000, 1_300_000))

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes), volume=next(states))

    runner = _runner(db, clock, loader)
    runner.run_once()
    clock.set(NOW + timedelta(seconds=3))
    runner.run_once()

    db.expire_all()
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrder).filter_by(order_id="blocked-order").one().status == "open"
    health = control.read_engine_health(db)
    assert any(
        blocker.startswith("corporate_action_unresolved:")
        for blocker in health.accounting_blockers
    ), health.accounting_blockers


# ---------------------------------------------------------------------------
# Step 4 named tests: mode switch, legacy evidence, fetch lock, overlap, daily
# ---------------------------------------------------------------------------


def test_switch_blocks_all_nonterminal_orders_and_unsettled_assets(paper_db):
    db = paper_db
    _account(db, mode="daily_open")
    empty_facts = ExecutionFacts(account_revision=0, observed_at=NOW)

    for index, status in enumerate(("pending_approval", "approved", "open")):
        order = PaperOrder(
            order_id=f"inflight-{index}",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            order_type="limit",
            stock_code=CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status=status,
        )
        db.add(order)
        db.commit()
        with pytest.raises(PaperModeConflict):
            control.set_execution_mode(
                db,
                "intraday_snapshot",
                actor="alice",
                facts=empty_facts,
                now=NOW,
            )
        db.expire_all()
        assert db.query(PaperAccount).one().execution_mode == "daily_open"
        db.delete(db.query(PaperOrder).filter_by(order_id=order.order_id).one())
        db.commit()

    switched = control.set_execution_mode(
        db, "intraday_snapshot", actor="alice", facts=empty_facts, now=NOW
    )
    assert switched.execution_mode == "intraday_snapshot"
    assert db.query(PaperAccount).one().ledger_start_at is not None

    db.add(
        PaperCorporateEntitlement(
            business_key="unsettled-assets",
            stock_code=CODE,
            action_type="cash_dividend",
            record_date=RECORD,
            ex_date=EX_DATE,
            pay_date=None,
            listing_date=EX_DATE,
            cash_per_share=Decimal("0.1000"),
            bonus_ratio=Decimal("0.1000"),
            eligible_quantity=100,
            receivable_cash=Decimal("10.0000"),
            pending_shares=10,
            tax_rate=Decimal("0.0000"),
            implemented=True,
            status="ex_date_receivable",
            source_id="fixture",
            vendor="fixture",
            terms_checksum="checksum-unsettled",
        )
    )
    db.commit()
    with pytest.raises(PaperCorporateActionUnresolved):
        control.set_execution_mode(
            db, "daily_open", actor="alice", facts=empty_facts, now=NOW
        )
    db.expire_all()
    assert db.query(PaperAccount).one().execution_mode == "intraday_snapshot"

    db.delete(db.query(PaperCorporateEntitlement).filter_by(business_key="unsettled-assets").one())
    db.commit()
    back = control.set_execution_mode(
        db, "daily_open", actor="alice", facts=empty_facts, now=NOW
    )
    assert back.execution_mode == "daily_open"
    assert back.revision >= 2


def test_switch_back_to_daily_requires_current_ledger_audit(paper_db):
    """A drifted ledger cannot be hidden by switching back to the daily model."""

    db = paper_db
    _account(db)

    # Materialized cash no longer agrees with the append-only replay.
    account = db.query(PaperAccount).one()
    account.cash = Decimal("1000020.0000")
    db.commit()
    with pytest.raises(PaperModeConflict) as blocked:
        control.set_execution_mode(
            db,
            "daily_open",
            actor="alice",
            facts=_facts(db, now=NOW),
            now=NOW,
        )
    assert "ledger_inconsistent" in str(blocked.value)
    assert "cash:" in str(blocked.value)
    db.expire_all()
    assert db.query(PaperAccount).one().execution_mode == "intraday_snapshot"

    # Restoring the projection makes the current audit pass and the switch legal.
    account = db.query(PaperAccount).one()
    account.cash = Decimal("1000000.0000")
    db.commit()
    switched = control.set_execution_mode(
        db,
        "daily_open",
        actor="alice",
        facts=_facts(db, now=NOW),
        now=NOW,
    )
    assert switched.execution_mode == "daily_open"

    # Clean intraday re-enable remains possible.
    again = control.set_execution_mode(
        db,
        "intraday_snapshot",
        actor="alice",
        facts=_facts(db, now=NOW),
        now=NOW,
    )
    assert again.execution_mode == "intraday_snapshot"

    # Soft receivables still block switching back with the existing corporate
    # error; the audit alone does not replace that rule.
    account = db.query(PaperAccount).one()
    _store_due_dividend(db, account)
    with pytest.raises(
        PaperCorporateActionUnresolved,
        match="corporate_action_receivable_unsettled",
    ):
        control.set_execution_mode(
            db,
            "daily_open",
            actor="alice",
            facts=_facts(db, now=NOW),
            now=NOW,
        )
    db.expire_all()
    assert db.query(PaperAccount).one().execution_mode == "intraday_snapshot"


def test_legacy_unreconciled_company_action_blocks_enablement(paper_db):
    db = paper_db
    account = _account(db, mode="daily_open")
    account.ledger_start_at = None
    db.commit()
    _unresolved_entitlement(db, business_key="legacy-unreconciled")

    with pytest.raises(PaperCorporateActionUnresolved):
        control.set_execution_mode(
            db,
            "intraday_snapshot",
            actor="alice",
            facts=ExecutionFacts(account_revision=0, observed_at=NOW),
            now=NOW,
        )

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.execution_mode == "daily_open"
    assert account.ledger_start_at is None, "a failed enable must not write the accounting start"


def test_enable_side_rejects_a_tampered_materialized_projection(paper_db):
    """Enabling intraday audits first; a drifted projection stays daily_open."""

    db = paper_db
    account = _account(db, mode="daily_open")
    account.ledger_start_at = None
    db.commit()

    # The append-only ledger is empty and consistent; only the materialized
    # cash projection is tampered with.
    account = db.query(PaperAccount).one()
    account.cash += Decimal("0.02")
    db.commit()

    with pytest.raises(PaperCorporateActionUnresolved) as blocked:
        control.set_execution_mode(
            db,
            "intraday_snapshot",
            actor="alice",
            facts=ExecutionFacts(account_revision=0, observed_at=NOW),
            now=NOW,
        )
    assert "ledger_inconsistent" in str(blocked.value)

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.execution_mode == "daily_open"
    assert account.ledger_start_at is None


def test_fetch_runs_without_mutation_lock(paper_db):
    db = paper_db
    _account(db)
    db.commit()
    db_path = str(db.bind.url.database)

    context = multiprocessing.get_context("spawn")
    ready, release = context.Event(), context.Event()
    holder = context.Process(target=_hold_mutation_lock, args=(db_path, ready, release))
    fetch_seen = Event()
    errors: list[Exception] = []

    def loader(session, codes, *, now):
        fetch_seen.set()
        return _facts(session, now=now, codes=set(codes))

    runner = _runner(db, Clock(), loader)

    def run() -> None:
        try:
            runner.run_once()
        except Exception as exc:  # PaperLedgerBusy is expected after the fetch
            errors.append(exc)

    holder.start()
    thread = Thread(target=run, daemon=True)
    try:
        assert ready.wait(timeout=30), "lock holder never acquired the mutation lock"
        thread.start()
        assert fetch_seen.wait(timeout=30), "the runner never fetched facts"
        # Keep the lock held until the runner has actually attempted its
        # post-fetch mutation; otherwise the test races its own release.
        thread.join(timeout=30)
        assert not thread.is_alive(), "runner waited instead of reporting busy"
        assert holder.is_alive(), "mutation lock holder exited too early"
    finally:
        release.set()
        thread.join(timeout=30)
        holder.join(timeout=30)
        if holder.is_alive():  # pragma: no cover - defensive cleanup
            holder.terminate()
            holder.join(timeout=5)

    assert not thread.is_alive()
    assert any(isinstance(exc, PaperLedgerBusy) for exc in errors), errors


def test_timeout_does_not_overlap_cycles(paper_db):
    db = paper_db
    _account(db)
    db.commit()

    entered = Event()
    release = Event()
    counts = {"active": 0, "max_active": 0, "calls": 0}
    guard_lock = Lock()

    def loader(session, codes, *, now):
        with guard_lock:
            counts["active"] += 1
            counts["calls"] += 1
            counts["max_active"] = max(counts["max_active"], counts["active"])
            call_number = counts["calls"]
        try:
            if call_number == 1:
                entered.set()
                assert release.wait(timeout=30), "test did not release the first cycle"
            return _facts(session, now=now, codes=set(codes))
        finally:
            with guard_lock:
                counts["active"] -= 1

    runner = _runner(db, Clock(), loader)
    runner.intraday_interval_s = 0.01
    runner.start()
    try:
        assert entered.wait(timeout=30), "runner did not start a cycle"
        time.sleep(0.15)
        assert counts["max_active"] == 1, "cycles overlapped instead of running serially"
        assert counts["calls"] == 1, "a new cycle started before the previous one finished"
        release.set()
        assert _wait_until(lambda: counts["calls"] >= 2, timeout=30)
        assert counts["max_active"] == 1
    finally:
        release.set()
        runner.stop()
        assert not runner.running


def test_daily_orders_keep_existing_schedule(paper_db, monkeypatch, tmp_path):
    from app.agent_runtime import artifacts
    from app.tools import execution
    from paper_evidence import propose_verified, seed_paper_evidence

    db = paper_db
    start = datetime(2026, 11, 16, 1, 30, tzinfo=timezone.utc)  # Monday 09:30
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(execution, "_now", lambda: start)
    db.add(AgentRun(run_id="paper-test", objective="daily schedule", status="completed"))
    db.commit()
    seed_paper_evidence(db, start)
    from app.agent_runtime.paper import service

    # The daily proposal validates the artifact against service._now_utc; bind
    # it to the fixture clock before proposing, not after.
    monkeypatch.setattr(service, "_now_utc", lambda: start)
    proposed = propose_verified(db, start)
    service.decide_approval(db, proposed["approval_id"], "approved")
    order = db.query(PaperOrder).one()
    assert order.target_trade_date == "2026-11-17"

    runner = PaperSoakRunner(
        interval_s=60.0,
        intraday_interval_s=3.0,
        session_factory=sessionmaker(
            bind=db.bind, autoflush=False, expire_on_commit=False
        ),
        clock=Clock(),
        facts_loader=lambda session, codes, *, now: _facts(
            session, now=now, codes=set(codes)
        ),
    )
    assert runner.interval_s == 60.0
    assert runner.intraday_interval_s == 3.0

    # 15:00 Shanghai: the legacy daily window has not opened yet.
    monkeypatch.setattr(
        service,
        "_now_utc",
        lambda: datetime(2026, 11, 17, 7, 0, tzinfo=timezone.utc),
    )
    runner.run_once()
    db.expire_all()
    assert db.query(PaperOrder).one().status == "approved"
    assert db.query(PaperFill).count() == 0

    # 15:30 Shanghai keeps the historical daily-open fill semantics.
    monkeypatch.setattr(
        service,
        "_now_utc",
        lambda: datetime(2026, 11, 17, 7, 30, tzinfo=timezone.utc),
    )
    runner.run_once()
    db.expire_all()
    assert db.query(PaperFill).count() == 1
    assert db.query(PaperOrder).one().status == "filled"


# ---------------------------------------------------------------------------
# Step 4 requirement: the judgement instant is read inside the ledger lock
# ---------------------------------------------------------------------------


def test_matching_judgement_uses_time_read_inside_lock(paper_db, monkeypatch):
    db = paper_db
    _account(db)
    _seed_order(db, order_id="lock-time", code=CODE, reserve=True)
    clock = Clock(NOW)

    @contextmanager
    def delayed_lock(_db):
        # Simulates waiting for the account lock: time advances while waiting.
        clock.set(NOW + timedelta(seconds=30))
        yield

    monkeypatch.setattr(matching, "paper_mutation_lock", delayed_lock)
    facts = _facts(db, now=NOW, codes={CODE}, volume=2_000_000)
    quote = facts.quotes[CODE]
    summary = matching.run_intraday_matching_cycle(
        db,
        facts=facts,
        qualifications={CODE: QuoteQualification(kind="advance", quote=quote)},
        now=NOW,
        clock=clock,
    )

    assert summary.filled == 0
    assert any("execution_facts_stale" in reason for reason in summary.reasons)
    db.expire_all()
    assert db.query(PaperFill).count() == 0


# ---------------------------------------------------------------------------
# Step 3 requirement: health heartbeat never bumps the economic revision
# ---------------------------------------------------------------------------


def test_health_heartbeat_does_not_change_revision(paper_db):
    db = paper_db
    _account(db)
    before = db.query(PaperAccount).one().revision

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes))

    runner = _runner(db, Clock(), loader)
    runner.run_once()
    runner.run_once()

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.revision == before
    health = control.read_engine_health(db)
    assert health.last_success_at is not None
    assert health.last_received_at is not None
    assert health.skip_reasons == [] or isinstance(health.skip_reasons, list)


# ---------------------------------------------------------------------------
# Review fixes: interval freshness, lock-time rejudge, resilient loop
# ---------------------------------------------------------------------------


def test_runner_interval_follows_runtime_mode_change(paper_db):
    """A mode switch in another process is visible on the very next round."""

    db = paper_db
    _account(db, mode="daily_open")
    factory = sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False)
    runner = PaperSoakRunner(
        interval_s=60.0,
        intraday_interval_s=3.0,
        session_factory=factory,
    )

    # The same long-lived session that reports daily_open first.
    assert runner._interval_for(db) == 60.0

    db.query(PaperAccount).one().execution_mode = "intraday_snapshot"
    db.commit()
    assert runner._interval_for(db) == 3.0


def test_engine_rejudges_after_slow_fetch_or_lock_wait(paper_db, monkeypatch):
    """Default-clock engine: a lock wait past the freshness window never fills."""

    db = paper_db
    _account(db)
    _seed_order(db, order_id="clock-order", code=CODE, reserve=True)
    clock = Clock()
    volumes = iter((1_000_000, 2_000_000))

    def loader(session, codes, *, now):
        return _facts(session, now=clock(), codes=set(codes), volume=next(volumes))

    monkeypatch.setattr(control, "_default_clock", clock)

    # First round establishes the baseline (no fill).
    first = control.run_paper_engine_cycle(
        db, clock=None, facts_loader=loader
    )["summary"]
    assert first.filled == 0

    @contextmanager
    def delayed_lock(_db):
        clock.set(NOW + timedelta(seconds=30))
        yield

    monkeypatch.setattr(matching, "paper_mutation_lock", delayed_lock)
    clock.set(NOW)
    second = control.run_paper_engine_cycle(
        db, clock=None, facts_loader=loader
    )["summary"]
    assert second.filled == 0, second
    assert any("execution_facts_stale" in reason for reason in second.reasons), second
    db.expire_all()
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperOrder).filter_by(order_id="clock-order").one().status == "open"


def test_runner_survives_transient_control_error(paper_db):
    db = paper_db
    _account(db)
    entered = Event()
    interval_calls = {"count": 0}

    def loader(session, codes, *, now):
        entered.set()
        return _facts(session, now=now, codes=set(codes))

    runner = _runner(db, Clock(), loader)
    runner.intraday_interval_s = 0.01
    original = runner._interval_for

    def flaky_interval(db_arg=None):
        interval_calls["count"] += 1
        if interval_calls["count"] == 1:
            raise RuntimeError("transient interval read")
        return original(db_arg)

    runner._interval_for = flaky_interval
    runner.start()
    try:
        assert entered.wait(timeout=30), "runner never recovered to run a cycle"
        assert runner.running is True
        assert interval_calls["count"] >= 2
    finally:
        runner.stop()
    assert runner.running is False
    health = control.read_engine_health(db)
    assert any("transient interval read" in item for item in health.anomalies), health.anomalies


# ---------------------------------------------------------------------------
# Final review exec I2: qualification uses the post-fetch judgement clock
# ---------------------------------------------------------------------------


def test_quote_qualification_uses_post_fetch_judgement(paper_db, monkeypatch):
    """A slow provider must not disqualify a snapshot as quote_age_out_of_bounds."""

    db = paper_db
    _account(db)
    from app.agent_runtime.paper.risk_settings import save_risk_setting

    save_risk_setting(
        db,
        CODE,
        Decimal("0.0500"),
        expected_version=0,
        actor="setter",
        now=NOW,
    )
    _seed_order(db, order_id="slow-fetch-order", code=CODE, reserve=True)
    clock = Clock()

    @dataclass
    class Fetch:
        advance: int
        volume: int = 1_000_000
        last: str = "10.0000"

    fetch = Fetch(advance=20)

    def loader(session, codes, *, now):
        clock.set(NOW + timedelta(seconds=fetch.advance))
        return _facts(
            session,
            now=clock(),
            codes=set(codes),
            volume=fetch.volume,
            last=fetch.last,
        )

    monkeypatch.setattr(control, "_default_clock", clock)

    first = control.run_paper_engine_cycle(db, clock=None, facts_loader=loader)
    assert first["qualified"][CODE] == "baseline", first["qualified"]
    assert first["summary"].filled == 0

    fetch.advance = 24
    fetch.volume = 1_100_000
    fetch.last = "9.9000"
    second = control.run_paper_engine_cycle(db, clock=None, facts_loader=loader)
    assert second["qualified"][CODE] == "advance", second["qualified"]
    assert second["summary"].filled == 1
    db.expire_all()
    fill = db.query(PaperFill).one()
    assert fill.price == Decimal("9.9000")


# ---------------------------------------------------------------------------
# Cleanup: health tells the truth about liveness, success and loaded evidence
# ---------------------------------------------------------------------------


def test_health_leader_expires_when_the_heartbeat_is_stale(paper_db):
    db = paper_db
    _account(db)

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes))

    control.run_paper_engine_cycle(db, clock=Clock(), facts_loader=loader)

    fresh = control.read_engine_health(db, now=NOW)
    assert fresh.leader is True
    assert fresh.last_received_at is not None

    # A dead process cannot keep publishing heartbeats: once the last
    # heartbeat is older than the staleness threshold the flag must clear.
    stale = control.read_engine_health(
        db, now=NOW + timedelta(seconds=control.LEADER_STALE_SECONDS + 1)
    )
    assert stale.leader is False
    assert stale.last_received_at is not None


def test_health_last_success_only_moves_on_a_completed_round(paper_db):
    db = paper_db
    account = _account(db)
    account.engine_status_json = {"ledger_inconsistent": True}
    db.commit()
    _seed_order(
        db,
        order_id="yesterday-open",
        status="open",
        trade_date=YESTERDAY,
        activated_at=NOW - timedelta(days=1),
        expires_at=_close(YESTERDAY),
        reserve=True,
    )

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes))

    outcome = control.run_paper_engine_cycle(
        db, clock=Clock(), facts_loader=loader
    )
    assert outcome["summary"].blockers == ("ledger_inconsistent",)
    # Expiry still ran before the ledger gate, so the blocked round must
    # report the count instead of dropping it from health.
    assert outcome["summary"].expired == 1
    health = control.read_engine_health(db, now=NOW)
    assert health.last_success_at is None
    assert health.last_received_at is not None


def test_engine_error_fallback_records_the_real_account_mode(
    paper_db, monkeypatch
):
    db = paper_db
    _account(db, mode="daily_open")

    def exploding_cycle(_db):
        raise RuntimeError("daily matching crashed")

    monkeypatch.setattr(
        "app.agent_runtime.paper.service.run_matching_cycle", exploding_cycle
    )
    with pytest.raises(RuntimeError, match="daily matching crashed"):
        control.run_paper_engine_cycle(db, clock=Clock())

    db.expire_all()
    status = db.query(PaperAccount).one().engine_status_json or {}
    assert status["runner"]["mode"] == "daily_open"
    assert "daily matching crashed" in status["runner"]["last_error"]


def test_cycle_summary_reports_expired_orders(paper_db):
    db = paper_db
    _account(db)
    _seed_order(
        db,
        order_id="yesterday-open",
        status="open",
        trade_date=YESTERDAY,
        activated_at=NOW - timedelta(days=1),
        expires_at=_close(YESTERDAY),
        reserve=True,
    )

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes))

    outcome = control.run_paper_engine_cycle(
        db, clock=Clock(), facts_loader=loader
    )
    assert outcome["summary"].expired == 1
    db.expire_all()
    assert db.query(PaperOrder).one().status == "expired"


def test_health_market_times_only_keep_current_holdings_and_active_orders(paper_db):
    db = paper_db
    account = _account(db)
    account.engine_status_json = {
        "runner": {
            "market_times": {
                CODE: NOW.isoformat(),
                THIRD: NOW.isoformat(),
            }
        }
    }
    db.commit()
    _seed_order(db, order_id="active-code", code=CODE, status="open")

    def loader(session, codes, *, now):
        return _facts(session, now=now, codes=set(codes))

    control.run_paper_engine_cycle(db, clock=Clock(), facts_loader=loader)
    health = control.read_engine_health(db, now=NOW)
    assert CODE in health.market_times
    assert THIRD not in health.market_times


# ---------------------------------------------------------------------------
# Cleanup: engine expiry must not erase a human approval decision
# ---------------------------------------------------------------------------


def test_expiry_preserves_the_human_approval_decision(paper_db):
    db = paper_db
    _account(db)
    decided_at = datetime(2026, 11, 16, 1, 0)  # fixed naive UTC
    approval = _approval(db, status="approved", expires_at=_close(YESTERDAY))
    approval.decided_by = "human-approver"
    approval.decided_at = decided_at
    db.commit()
    _seed_order(
        db,
        order_id="human-approved",
        trade_date=TODAY,
        activated_at=NOW - timedelta(minutes=5),
        expires_at=_close(YESTERDAY),
        approval=approval,
    )

    assert control.expire_intraday_orders(db, now=NOW) == 1

    db.expire_all()
    order = db.query(PaperOrder).filter_by(order_id="human-approved").one()
    assert order.status == "expired"
    stored = db.get(ApprovalRecord, approval.id)
    assert stored.status == "expired"
    assert stored.decided_by == "human-approver"
    assert stored.decided_at == decided_at


def test_expiry_stamps_engine_actor_on_a_pending_approval(paper_db):
    db = paper_db
    _account(db)
    approval = _approval(db, status="pending", expires_at=_close(YESTERDAY))
    _seed_order(
        db,
        order_id="engine-expired",
        trade_date=TODAY,
        activated_at=NOW - timedelta(minutes=5),
        expires_at=_close(YESTERDAY),
        approval=approval,
    )

    assert control.expire_intraday_orders(db, now=NOW) == 1

    db.expire_all()
    order = db.query(PaperOrder).filter_by(order_id="engine-expired").one()
    assert order.status == "expired"
    stored = db.get(ApprovalRecord, approval.id)
    assert stored.status == "expired"
    assert stored.decided_by == control.ENGINE_ACTOR
    assert stored.decided_at == naive_utc(NOW)


def test_removed_dead_engine_helpers_stay_removed():
    from app.agent_runtime.paper import control, intraday_rules, locking

    assert not hasattr(locking, "paper_mutation_lock_depth")
    assert not hasattr(control, "recovery_required")
    assert not hasattr(intraday_rules, "MAIN_BOARD_PREFIXES")
