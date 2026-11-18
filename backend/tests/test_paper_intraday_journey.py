"""Task 14: cross-layer intraday paper-trading journey and fault injection.

One file-backed temporary SQLite database carries the whole lifecycle:
risk setting -> preview -> confirmation -> baseline/advance fill -> T+1 reject
-> next-day sell -> agent proposal/approval/cancel -> record-date, ex-date,
payment and bonus listing -> restart replay.

The second case injects a failure before commit, loses the successful response
and retries idempotently, and proves an AgentRun/artifact referenced by the
ledger cannot be deleted.  Nothing here touches a market provider, a real
trading session or ``backend/stock_backtest.db``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.agent_runtime import artifacts
from app.agent_runtime.paper import corporate_actions, orders
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    ExecutionFacts,
    OrderIntent,
    QuoteEvidence,
    SecurityRules,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import PaperOrderNotExecutable
from app.agent_runtime.paper.ledger import (
    audit_paper_ledger,
    read_account_facts,
    replay_paper_ledger,
)
from app.agent_runtime.paper.money import money
from app.agent_runtime.paper.queries import get_paper_summary
from app.agent_runtime.paper.risk_settings import save_risk_setting
from app.agent_runtime.paper.soak import PaperSoakRunner
from app.agent_runtime.stores import create_stores
from app.config import settings as app_settings
from app.domain.risk import RiskLimits
from app.models.agent_runtime import AgentRun, ApprovalRecord, ArtifactRecord
from app.models.analysis import AnalysisRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderReservation,
    PaperPosition,
    PaperRiskCheck,
)
from app.services.corporate_actions import store_metadata_batch
from app.services.maintenance import purge_old_analysis
from app.services.market_data import digest, naive_utc
from app.services.paper_intraday_risk import ENGINE_VERSION, POLICY_VERSION

SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = "sh.600000"
RUN = "run-journey"

DAY1 = date(2026, 11, 17)
DAY2 = date(2026, 11, 18)
DAY3 = date(2026, 11, 19)
DAY4 = date(2026, 11, 20)

NOW = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)  # 10:00 Asia/Shanghai
DAY2_NOW = datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc)
EX_NOW = datetime(2026, 11, 18, 7, 30, tzinfo=timezone.utc)  # 15:30 Shanghai
PAY_NOW = datetime(2026, 11, 19, 2, 0, tzinfo=timezone.utc)
LIST_NOW = datetime(2026, 11, 20, 2, 0, tzinfo=timezone.utc)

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


class Clock:
    """Settable aware-UTC clock shared with the runner."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Clock requires an aware datetime")
        self.now = value
        return self.now


def _account(db) -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal("1000000.0000"),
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


def _quote(
    code: str = CODE,
    *,
    now: datetime,
    volume: int = 1_000_000,
    last: str = "10.0000",
) -> QuoteEvidence:
    market_at = now - timedelta(seconds=3)
    received_at = now - timedelta(seconds=1)
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal("10.0000"),
        volume_shares=volume,
        market_at=market_at,
        received_at=received_at,
        source_id=f"fixture:{code}:{market_at.isoformat()}:{volume}",
        vendor="fixture",
        fingerprint=f"fp-{code}-{market_at.isoformat()}-{volume}-{last}",
        status="ok",
        stale=False,
    )


def _rules(code: str = CODE, *, day: date) -> SecurityRules:
    return SecurityRules(
        stock_code=code,
        trade_date=day,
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
    db,
    codes: set[str] | tuple[str, ...],
    *,
    now: datetime,
    volume: int = 1_000_000,
    last: str = "10.0000",
    actions: CorporateActionBundle | None = None,
) -> ExecutionFacts:
    account = read_account_facts(db, now=now)
    ordered = sorted(codes)
    return ExecutionFacts(
        account_revision=account.revision,
        quotes={
            code: _quote(code, now=now, volume=volume, last=last) for code in ordered
        },
        rules={code: _rules(code, day=now.astimezone(SHANGHAI).date()) for code in ordered},
        prior_volumes={code: 1_000_000 for code in ordered},
        actions=actions or CorporateActionBundle(),
        observed_at=now,
    )


def _intent(
    side: str = "buy", quantity: int = 100, price: str = "10.0000"
) -> OrderIntent:
    return OrderIntent(CODE, side, quantity, Decimal(price))


def _artifact(
    db,
    tmp_path,
    monkeypatch,
    intent: OrderIntent,
    *,
    now: datetime,
    run_id: str = RUN,
) -> int:
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    version = int(db.query(PaperAccount).one().risk_settings_version or 0)
    payload = {
        "engine_version": ENGINE_VERSION,
        "policy_version": POLICY_VERSION,
        "run_id": run_id,
        "execution_mode": "intraday_snapshot",
        "as_of": now.isoformat(),
        "account_id": "default",
        "account_revision": read_account_facts(db, now=now).revision,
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
        f"risk-{run_id}-{now.timestamp()}.json",
        payload,
    )
    assert record is not None
    return int(record["id"])


def _runner(db, clock: Clock, loader) -> PaperSoakRunner:
    factory = sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False)
    return PaperSoakRunner(
        intraday_interval_s=0.01,
        session_factory=factory,
        clock=clock,
        facts_loader=loader,
    )


def _counts(db) -> dict[str, int]:
    db.expire_all()
    return {
        "orders": db.query(PaperOrder).count(),
        "fills": db.query(PaperFill).count(),
        "authorizations": db.query(PaperOrderAuthorization).count(),
        "reservations": db.query(PaperOrderReservation).count(),
        "cash_events": db.query(PaperCashEvent).count(),
    }


def _reconcile(
    db,
    *,
    now: datetime,
    cash: str,
    reserved: str = "0.0000",
    listed: int = 0,
    pending: int = 0,
    receivable: str = "0.0000",
    cost: str = "0.0000",
) -> None:
    """Every projection agrees with the append-only replay after a stage."""

    db.expire_all()
    account = db.query(PaperAccount).one()
    facts = read_account_facts(db, now=now)
    replay = replay_paper_ledger(db)
    audit = audit_paper_ledger(db)
    summary = get_paper_summary(db, now=now)

    assert audit.ok, (audit.differences, audit.blockers)
    assert audit.differences == ()
    assert money(account.cash) == money(cash)
    assert facts.cash == money(cash)
    assert replay.cash == money(cash)
    assert summary.cash == money(cash)

    active_rows = [
        row
        for row in db.query(PaperOrderReservation)
        if row.status == "active"
    ]
    materialized_reserved = money(
        sum((money(row.cash_reserved) for row in active_rows), Decimal("0"))
    )
    replayed_reserved = money(sum(replay.reservations.values(), Decimal("0")))
    assert materialized_reserved == money(reserved)
    assert replayed_reserved == money(reserved)
    assert facts.active_reservations == {
        row.order_id: money(row.cash_reserved)
        for row in active_rows
        if money(row.cash_reserved) > 0
    }
    assert summary.reserved_cash == money(reserved)
    assert summary.available_cash == money(money(cash) - money(reserved))

    assert ledger_receivable(db) == money(receivable)
    assert facts.receivable == money(receivable)
    assert replay.receivable == money(receivable)
    assert summary.receivable == money(receivable)

    position = db.query(PaperPosition).filter_by(stock_code=CODE).one_or_none()
    db_listed = int(position.quantity or 0) if position is not None else 0
    db_pending = int(position.pending_quantity or 0) if position is not None else 0
    db_cost = money(position.total_cost) if position is not None else money("0")
    assert db_listed == listed
    assert db_pending == pending
    assert db_cost == money(cost)
    assert replay.listed_quantities.get(CODE, 0) == listed
    assert replay.pending_quantities.get(CODE, 0) == pending
    assert replay.total_costs.get(CODE, money("0")) == money(cost)

    views = {view.stock_code: view for view in summary.positions}
    if listed or pending:
        assert views[CODE].listed_quantity == listed
        assert views[CODE].pending_quantity == pending
        assert money(views[CODE].total_cost) == money(cost)
    else:
        assert CODE not in views

    assert account.ledger_seq == replay.last_ledger_seq
    assert account.ledger_seq == _highest_ledger_seq(db)


def ledger_receivable(db) -> Decimal:
    return money(
        sum(
            (money(row.receivable_cash) for row in db.query(PaperCorporateEntitlement)),
            Decimal("0"),
        )
    )


def _highest_ledger_seq(db) -> int:
    fill_seq = db.query(sa.func.max(PaperFill.ledger_seq)).scalar() or 0
    action_seq = (
        db.query(sa.func.max(PaperCorporateActionEvent.ledger_seq)).scalar() or 0
    )
    return int(max(fill_seq, action_seq))


def _dividend_row(
    *,
    record: date = DAY1,
    ex: date = DAY2,
    pay: date | None = DAY3,
    listing: date | None = DAY4,
    cash: str = "0.1",
    bonus: str = "0.2",
) -> dict:
    return {
        "code": CODE,
        "dividOperateDate": ex.isoformat(),
        "dividRegistDate": record.isoformat(),
        "dividPlanDate": "2026-11-02",
        "dividPayDate": pay.isoformat() if pay else "",
        "dividStockMarketDate": listing.isoformat() if listing else "",
        "dividCashPsBeforeTax": cash,
        "dividCashPsAfterTax": cash,
        "dividStocksPs": bonus,
        "dividReserveToStockPs": "",
    }


def _factor_row(*, ex: date = DAY2, factor: str = "1.1") -> dict:
    return {
        "code": CODE,
        "dividOperateDate": ex.isoformat(),
        "backAdjustFactor": factor,
    }


def _store_coverage(db, *, now: datetime) -> None:
    start, end = corporate_actions.corporate_action_coverage_window(
        db, {CODE}, now=now
    )
    for kind, rows in (
        ("dividend", [_dividend_row()]),
        ("adjustment_factor", [_factor_row()]),
    ):
        store_metadata_batch(
            db,
            CODE,
            kind,
            rows,
            start=start,
            end=end,
            provider="fixture",
            observed_at=naive_utc(now),
        )
    db.commit()


def _settle(db, *, now: datetime) -> None:
    _store_coverage(db, now=now)
    bundle = corporate_actions.load_corporate_action_bundle(db, {CODE}, now=now)
    assert bundle.missing == frozenset(), bundle.missing
    result = corporate_actions.settle_corporate_actions(db, bundle, now=now)
    db.commit()
    assert result.blockers == [], result.blockers


# ---------------------------------------------------------------------------
# Named journey test
# ---------------------------------------------------------------------------


def test_manual_agent_corporate_restart_journey(paper_db, tmp_path, monkeypatch):
    db = paper_db
    _account(db)
    _reconcile(db, now=NOW, cash="1000000.0000")

    # 1. Explicit human risk setting, version 0 -> 1.
    snapshot = save_risk_setting(
        db,
        CODE,
        Decimal("0.0500"),
        expected_version=0,
        actor="human",
        now=NOW,
    )
    assert snapshot.version == 1
    assert snapshot.stops[CODE] == Decimal("0.0500")

    # 2. Preview is read-only: no order, authorization, freeze or cash move.
    intent = _intent("buy", 200, "10.0000")
    facts = _facts(db, {CODE}, now=NOW)
    preview = orders.preview_manual_order(
        db, intent, actor="human", facts=facts, now=NOW
    )
    assert preview.risk["allowed"] is True, preview.risk
    assert preview.risk_settings_version == 1
    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    assert db.query(PaperOrderReservation).count() == 0
    _reconcile(db, now=NOW, cash="1000000.0000")

    # 3. Explicit confirmation freezes cash but does not fill.
    confirmed = orders.confirm_manual_order(
        db,
        intent,
        preview_id=preview.preview_id,
        idempotency_key="manual-buy-1",
        actor="human",
        facts=facts,
        now=NOW,
    )
    assert confirmed.status == "open"
    assert confirmed.source == "manual"
    assert confirmed.execution_mode == "intraday_snapshot"
    db.expire_all()
    assert db.query(PaperOrderAuthorization).one().status == "active"
    assert db.query(PaperOrderReservation).one().cash_reserved == Decimal("2005.0200")
    _reconcile(db, now=NOW, cash="1000000.0000", reserved="2005.0200")
    assert db.query(PaperFill).count() == 0

    # 4. First snapshot is only a baseline; the next causal advance fills.
    market = {"volume": 1_000_000, "last": "10.0000"}
    clock = Clock(NOW + timedelta(seconds=10))

    def loader(session, codes, *, now):
        return _facts(
            session,
            set(codes),
            now=now,
            volume=market["volume"],
            last=market["last"],
        )

    runner = _runner(db, clock, loader)
    assert runner.run_once()["leader"] is True
    db.expire_all()
    assert db.query(PaperFill).count() == 0, "baseline snapshot must not fill"
    assert db.query(PaperOrder).one().status == "open"

    market.update(volume=1_100_000, last="9.9000")
    clock.set(NOW + timedelta(seconds=20))
    runner.run_once()
    db.expire_all()
    fill = db.query(PaperFill).one()
    assert fill.price == Decimal("9.9000")
    assert fill.quantity == 200
    assert fill.ledger_seq == 1
    assert db.query(PaperOrder).one().status == "filled"
    assert db.query(PaperOrderReservation).one().status == "released"
    _reconcile(
        db,
        now=NOW + timedelta(seconds=20),
        cash="998014.9802",
        listed=200,
        cost="1980.0000",
    )

    # 5. T+1: shares bought today are not sellable today.
    blocked = orders.preview_manual_order(
        db,
        _intent("sell", 100, "9.9000"),
        actor="human",
        facts=_facts(db, {CODE}, now=NOW + timedelta(seconds=30), volume=1_200_000, last="9.9000"),
        now=NOW + timedelta(seconds=30),
    )
    assert blocked.risk["allowed"] is False
    assert blocked.risk["reason_code"] == "t_plus_one"
    with pytest.raises(PaperOrderNotExecutable, match="preview_rejected:t_plus_one"):
        orders.confirm_manual_order(
            db,
            _intent("sell", 100, "9.9000"),
            preview_id=blocked.preview_id,
            idempotency_key="manual-sell-t1",
            actor="human",
            facts=_facts(db, {CODE}, now=NOW + timedelta(seconds=30), volume=1_200_000, last="9.9000"),
            now=NOW + timedelta(seconds=30),
        )
    assert db.query(PaperOrder).count() == 1
    assert db.query(PaperOrderAuthorization).count() == 1
    assert db.query(PaperOrderReservation).filter_by(status="active").count() == 0
    _reconcile(
        db,
        now=NOW + timedelta(seconds=30),
        cash="998014.9802",
        listed=200,
        cost="1980.0000",
    )

    # 6. Next session: the same shares are sellable and a real sell fills.
    sell_preview = orders.preview_manual_order(
        db,
        _intent("sell", 100, "10.0000"),
        actor="human",
        facts=_facts(db, {CODE}, now=DAY2_NOW, volume=2_000_000),
        now=DAY2_NOW,
    )
    assert sell_preview.risk["allowed"] is True, sell_preview.risk.get("reason_code")
    orders.confirm_manual_order(
        db,
        _intent("sell", 100, "10.0000"),
        preview_id=sell_preview.preview_id,
        idempotency_key="manual-sell-day2",
        actor="human",
        facts=_facts(db, {CODE}, now=DAY2_NOW, volume=2_000_000),
        now=DAY2_NOW,
    )
    day2_market = {"volume": 2_000_000, "last": "10.0000"}
    day2_clock = Clock(DAY2_NOW + timedelta(seconds=10))

    def day2_loader(session, codes, *, now):
        return _facts(
            session,
            set(codes),
            now=now,
            volume=day2_market["volume"],
            last=day2_market["last"],
        )

    # ``created_at`` defaults to the real wall clock; pin it to the simulated
    # session so the fixture is not mistaken for a previous-day order.
    db.expire_all()
    sell_order = db.query(PaperOrder).filter_by(side="sell", status="open").one()
    sell_order.created_at = naive_utc(DAY2_NOW)
    db.commit()

    day2_runner = _runner(db, day2_clock, day2_loader)
    day2_runner.run_once()  # recovery + baseline
    db.expire_all()
    assert db.query(PaperFill).count() == 1
    day2_market.update(volume=2_100_000, last="10.0000")
    day2_clock.set(DAY2_NOW + timedelta(seconds=20))
    day2_runner.run_once()
    db.expire_all()
    assert db.query(PaperFill).count() == 2
    sell_fill = (
        db.query(PaperFill)
        .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
        .filter(PaperOrder.side == "sell")
        .one()
    )
    assert sell_fill.price == Decimal("10.0000")
    _reconcile(
        db,
        now=DAY2_NOW + timedelta(seconds=20),
        cash="999009.4702",
        listed=100,
        cost="990.0000",
    )

    # 7. Agent proposal is paper-only until a human approval freezes and opens it.
    agent_now = DAY2_NOW + timedelta(minutes=5)
    db.add(AgentRun(run_id=RUN, objective="journey proposal"))
    db.commit()
    artifact_id = _artifact(
        db, tmp_path, monkeypatch, _intent("buy", 100, "10.0000"), now=agent_now
    )
    proposal = orders.propose_intraday_order(
        db,
        _intent("buy", 100, "10.0000"),
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="agent-proposal-1",
        actor="agent",
        facts=_facts(db, {CODE}, now=agent_now, volume=2_200_000),
        now=agent_now,
    )
    assert proposal.status == "pending_approval"
    db.expire_all()
    proposal_row = (
        db.query(PaperOrder).filter_by(order_id=proposal.order_id).one()
    )
    assert proposal_row.approval_id is not None
    approval_id = int(proposal_row.approval_id)
    assert db.query(PaperOrderReservation).filter_by(status="active").count() == 0
    _reconcile(
        db,
        now=agent_now,
        cash="999009.4702",
        listed=100,
        cost="990.0000",
    )

    approve_now = agent_now + timedelta(seconds=10)
    approved = orders.decide_intraday_approval(
        db,
        approval_id,
        "approved",
        actor="human",
        facts=_facts(db, {CODE}, now=approve_now, volume=2_300_000),
        now=approve_now,
    )
    assert approved.status == "open"
    db.expire_all()
    approval = db.get(ApprovalRecord, approval_id)
    assert approval.status == "approved"
    assert approval.decided_by == "human"
    authorization = (
        db.query(PaperOrderAuthorization)
        .filter_by(order_id=approved.order_id)
        .one()
    )
    assert authorization.status == "active"
    assert authorization.source == "agent"
    assert (
        db.query(PaperOrderReservation)
        .filter_by(order_id=approved.order_id)
        .one()
        .cash_reserved
        == Decimal("1005.0100")
    )
    _reconcile(
        db,
        now=approve_now,
        cash="999009.4702",
        reserved="1005.0100",
        listed=100,
        cost="990.0000",
    )

    # 8. User cancellation releases the freeze and expires the approval atomically.
    cancel_now = approve_now + timedelta(seconds=10)
    cancelled = orders.cancel_paper_order(
        db, approved.order_id, actor="human", run_id=None, now=cancel_now
    )
    assert cancelled.status == "cancelled"
    db.expire_all()
    assert (
        db.query(PaperOrderReservation)
        .filter_by(order_id=approved.order_id)
        .one()
        .status
        == "released"
    )
    assert (
        db.query(PaperOrderAuthorization)
        .filter_by(order_id=approved.order_id)
        .one()
        .status
        == "revoked"
    )
    assert db.get(ApprovalRecord, approval_id).status == "expired"
    _reconcile(
        db,
        now=cancel_now,
        cash="999009.4702",
        listed=100,
        cost="990.0000",
    )

    # 9. Record date / ex-date: 200 shares close the record date; the bonus
    #    keeps 40 shares pending until the listing date.
    _settle(db, now=EX_NOW)
    db.expire_all()
    entitlement = db.query(PaperCorporateEntitlement).order_by(
        PaperCorporateEntitlement.id.asc()
    ).all()
    assert len(entitlement) == 2  # cash dividend + bonus
    cash_terms = next(row for row in entitlement if row.action_type == "cash_dividend")
    bonus_terms = next(row for row in entitlement if row.action_type == "bonus")
    assert cash_terms.eligible_quantity == 200
    assert cash_terms.receivable_cash == Decimal("20.0000")
    assert bonus_terms.pending_shares == 40
    _reconcile(
        db,
        now=EX_NOW,
        cash="999009.4702",
        listed=100,
        pending=40,
        receivable="20.0000",
        cost="990.0000",
    )

    # 10. Payment date moves the receivable into cash exactly once.
    _settle(db, now=PAY_NOW)
    _reconcile(
        db,
        now=PAY_NOW,
        cash="999029.4702",
        listed=100,
        pending=40,
        receivable="0.0000",
        cost="990.0000",
    )
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 1

    # 11. Listing date makes the bonus shares sellable; the cost pool is unchanged.
    _settle(db, now=LIST_NOW)
    _reconcile(
        db,
        now=LIST_NOW,
        cash="999029.4702",
        listed=140,
        pending=0,
        receivable="0.0000",
        cost="990.0000",
    )

    # 12. Restart: a fresh session replays the ledger and a fresh runner neither
    #     fabricates a fill nor changes the reconciled account.
    factory = sessionmaker(bind=db.bind, autoflush=False, expire_on_commit=False)
    restarted = factory()
    try:
        replay = replay_paper_ledger(restarted)
        assert replay.cash == Decimal("999029.4702")
        assert replay.listed_quantities.get(CODE) == 140
        assert replay.pending_quantities == {}
        assert replay.total_costs.get(CODE) == Decimal("990.0000")
        assert replay.last_ledger_seq == db.query(PaperAccount).one().ledger_seq
    finally:
        restarted.close()

    restart_clock = Clock(LIST_NOW + timedelta(seconds=10))
    restart_market = {"volume": 3_000_000}
    fills_before = db.query(PaperFill).count()

    def restart_loader(session, codes, *, now):
        return _facts(
            session,
            set(codes),
            now=now,
            volume=restart_market["volume"],
            last="10.0000",
        )

    restart_runner = _runner(db, restart_clock, restart_loader)
    assert restart_runner.run_once()["leader"] is True
    db.expire_all()
    assert db.query(PaperFill).count() == fills_before
    _reconcile(
        db,
        now=LIST_NOW + timedelta(seconds=10),
        cash="999029.4702",
        listed=140,
        pending=0,
        receivable="0.0000",
        cost="990.0000",
    )


# ---------------------------------------------------------------------------
# Fault injection, response loss and Run/evidence retention
# ---------------------------------------------------------------------------


def test_fault_injection_and_run_deletion_cannot_erase_ledger(
    paper_db, tmp_path, monkeypatch
):
    db = paper_db
    _account(db)
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="human", now=NOW
    )
    db.add(AgentRun(run_id=RUN, objective="fault injection"))
    db.commit()

    # 1. A failure before commit rolls back the order, authorization, freeze and
    #    risk evidence; it cannot leave a half-order behind.
    preview = orders.preview_manual_order(
        db,
        _intent(),
        actor="human",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    preview_checks = db.query(PaperRiskCheck).filter_by(stage="preview").count()
    with monkeypatch.context() as patch:
        def boom(*_args, **_kwargs):
            raise RuntimeError("injected before commit")

        patch.setattr(orders, "_write_risk_check", boom)
        with pytest.raises(RuntimeError, match="injected before commit"):
            orders.confirm_manual_order(
                db,
                _intent(),
                preview_id=preview.preview_id,
                idempotency_key="fault-1",
                actor="human",
                facts=_facts(db, {CODE}, now=NOW),
                now=NOW,
            )
    db.expire_all()
    assert db.query(PaperOrder).count() == 0
    assert db.query(PaperOrderAuthorization).count() == 0
    assert db.query(PaperOrderReservation).count() == 0
    assert db.query(PaperRiskCheck).filter_by(stage="preview").count() == preview_checks
    assert db.query(PaperRiskCheck).filter_by(stage="activation").count() == 0
    _reconcile(db, now=NOW, cash="1000000.0000")

    # 2. Commit succeeds but the response never reaches the caller.  Repeating
    #    the exact idempotent confirmation returns the original order exactly
    #    once and never freezes twice.
    preview = orders.preview_manual_order(
        db,
        _intent(),
        actor="human",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    first = orders.confirm_manual_order(
        db,
        _intent(),
        preview_id=preview.preview_id,
        idempotency_key="manual-lost-1",
        actor="human",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    db.expire_all()
    revision_after_commit = db.query(PaperAccount).one().revision
    retried = orders.confirm_manual_order(
        db,
        _intent(),
        preview_id=preview.preview_id,
        idempotency_key="manual-lost-1",
        actor="human",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    assert retried.order_id == first.order_id
    db.expire_all()
    assert db.query(PaperOrder).count() == 1
    assert db.query(PaperOrderAuthorization).count() == 1
    assert db.query(PaperOrderReservation).count() == 1
    assert db.query(PaperAccount).one().revision == revision_after_commit
    _reconcile(db, now=NOW, cash="1000000.0000", reserved="1005.0100")

    # 3. An agent proposal is idempotent under its Run and must not be erased by
    #    deleting the Run, its approval or the risk artifact it references.
    artifact_id = _artifact(
        db, tmp_path, monkeypatch, _intent("buy", 200, "10.0000"), now=NOW
    )
    proposal = orders.propose_intraday_order(
        db,
        _intent("buy", 200, "10.0000"),
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="agent-fault-1",
        actor="agent",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    assert proposal.status == "pending_approval"
    db.expire_all()
    approval_id = int(
        db.query(PaperOrder)
        .filter_by(order_id=proposal.order_id)
        .one()
        .approval_id
    )
    assert db.query(PaperOrderReservation).filter_by(status="active").count() == 1

    repeated = orders.propose_intraday_order(
        db,
        _intent("buy", 200, "10.0000"),
        run_id=RUN,
        risk_artifact_id=artifact_id,
        idempotency_key="agent-fault-1",
        actor="agent",
        facts=_facts(db, {CODE}, now=NOW),
        now=NOW,
    )
    assert repeated.order_id == proposal.order_id
    db.expire_all()
    assert db.query(PaperOrder).filter_by(source="agent").count() == 1
    assert db.query(ApprovalRecord).filter_by(run_id=RUN).count() == 1

    def _blocked(statement):
        with pytest.raises(IntegrityError):
            db.execute(statement)
            db.commit()
        db.rollback()

    _blocked(sa.delete(AgentRun).where(AgentRun.run_id == RUN))
    _blocked(sa.delete(ApprovalRecord).where(ApprovalRecord.id == approval_id))
    _blocked(sa.delete(ArtifactRecord).where(ArtifactRecord.id == artifact_id))
    assert db.query(AgentRun).filter_by(run_id=RUN).count() == 1
    assert db.query(ApprovalRecord).filter_by(id=approval_id).count() == 1
    assert db.query(ArtifactRecord).filter_by(id=artifact_id).count() == 1
    assert db.query(PaperOrder).filter_by(order_id=proposal.order_id).count() == 1

    # 4. The only existing cleanup entry deletes AnalysisRecord rows; it must
    #    never touch paper accounting facts.
    old = AnalysisRecord(
        stock_code=CODE,
        analysis_date=DAY1,
        mode="quick",
        final_signal="hold",
        final_confidence=0.5,
        duration_s=1.0,
        created_at=naive_utc(NOW - timedelta(days=400)),
    )
    db.add(old)
    db.commit()
    counts_before = _counts(db)
    deleted = purge_old_analysis(days=180, db=db)
    db.commit()
    assert deleted == 1
    assert db.query(AnalysisRecord).count() == 0
    assert _counts(db) == counts_before
