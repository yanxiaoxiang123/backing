"""Atomic paper-accounting primitives, unified replay and audit.

Design 6.2 (freezes), section 8 (audit) and 9 (equity, corporate actions,
replay). Every test uses an isolated temporary SQLite file from ``paper_db``;
no test touches ``backend/stock_backtest.db`` or a live provider.
"""

from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from app.agent_runtime.paper import ledger
from app.agent_runtime.paper.contracts import OrderIntent, economic_fingerprint
from app.agent_runtime.paper.errors import PaperOrderNotExecutable
from app.models.agent_runtime import AgentRun  # noqa: F401 - registers agent_runs FK target
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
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
TODAY = date(2026, 11, 17)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _account(db: Session, *, cash: str = "1000000.0000") -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal(cash),
        initial_cash=Decimal("1000000.0000"),
        ledger_seq=0,
        revision=0,
    )
    db.add(row)
    db.commit()
    return row


def _order(
    db: Session,
    now: datetime,
    *,
    order_id: str = "ord-1",
    stock_code: str = CODE,
    side: str = "buy",
    quantity: int = 100,
    limit_price: str | None = "10.0000",
    status: str = "open",
) -> PaperOrder:
    order = PaperOrder(
        order_id=order_id,
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=stock_code,
        side=side,
        quantity=quantity,
        limit_price=Decimal(limit_price) if limit_price is not None else None,
        status=status,
        activated_at=naive_utc(now),
        trade_date=TODAY.isoformat(),
    )
    db.add(order)
    db.commit()
    return order


def _fingerprint(order: PaperOrder) -> str:
    return economic_fingerprint(
        OrderIntent(
            order.stock_code,
            order.side,
            order.quantity,
            Decimal(str(order.limit_price)),
        )
    )


def _authorization(
    db: Session,
    order: PaperOrder,
    now: datetime,
    *,
    status: str = "active",
    params_fingerprint: str | None = None,
    expires_at: datetime | None = None,
) -> PaperOrderAuthorization:
    row = PaperOrderAuthorization(
        order_id=order.order_id,
        authenticated_by="user",
        authorized_at=naive_utc(now),
        params_fingerprint=params_fingerprint or _fingerprint(order),
        source="manual",
        expires_at=expires_at,
        status=status,
    )
    db.add(row)
    db.commit()
    return row


def _evidence(db: Session, order: PaperOrder, now: datetime) -> tuple[int, int]:
    """Create the risk-check and quote-evidence rows a fill must reference."""
    risk = PaperRiskCheck(
        check_id=f"check-{order.order_id}",
        account_id="default",
        order_id=order.order_id,
        stage="fill",
        allowed=True,
        reason_code="allowed",
        input_json={"order_id": order.order_id},
        input_fingerprint=f"input-{order.order_id}",
        account_revision=0,
        rules_version="paper-rules-v1",
        engine_version="paper-engine-v1",
        policy_version="paper-policy-v1",
        settings_version=0,
        checksum=f"checksum-{order.order_id}",
    )
    quote = PaperQuoteEvidence(
        evidence_id=f"quote-{order.order_id}",
        stock_code=order.stock_code,
        last_price=Decimal("9.9000"),
        previous_close=Decimal("9.8000"),
        volume_shares=100000,
        market_at=naive_utc(now),
        received_at=naive_utc(now),
        source_id=f"tencent:{order.stock_code}",
        vendor="tencent",
        fingerprint=f"fingerprint-{order.order_id}",
        status="ok",
    )
    db.add_all([risk, quote])
    db.commit()
    return risk.id, quote.id


def _entitlement(
    db: Session,
    *,
    business_key: str = "div-1",
    stock_code: str = CODE,
    receivable: str = "0.0000",
    pending_shares: int = 0,
) -> PaperCorporateEntitlement:
    row = PaperCorporateEntitlement(
        business_key=business_key,
        stock_code=stock_code,
        action_type="cash_dividend",
        record_date=date(2026, 11, 10),
        ex_date=date(2026, 11, 11),
        pay_date=date(2026, 11, 17),
        cash_per_share=Decimal("0.1000"),
        bonus_ratio=Decimal("0.0000"),
        eligible_quantity=1000,
        receivable_cash=Decimal(receivable),
        pending_shares=pending_shares,
        tax_rate=Decimal("0.0000"),
        implemented=True,
        status="pending",
        source_id="fixture",
        vendor="fixture",
        terms_checksum=f"checksum-{business_key}",
    )
    db.add(row)
    db.commit()
    return row


def _corporate_event(
    db: Session,
    business_key: str,
    *,
    stage: str,
    ledger_seq: int,
    cash_amount: str = "0.0000",
    shares_delta: int = 0,
    cash_event_id: int | None = None,
) -> PaperCorporateActionEvent:
    row = PaperCorporateActionEvent(
        account_id="default",
        business_key=business_key,
        stage=stage,
        ledger_seq=ledger_seq,
        effective_date=date(2026, 11, 17),
        recorded_at=datetime(2026, 11, 17, 1, 30),
        cash_amount=Decimal(cash_amount),
        shares_delta=shares_delta,
        cash_event_id=cash_event_id,
    )
    db.add(row)
    db.flush()
    return row


def _cash_event(db: Session, seq: int, event_type: str, amount: str) -> PaperCashEvent:
    row = PaperCashEvent(
        seq=seq,
        event_type=event_type,
        amount=Decimal(amount),
        detail_json={"fixture": True},
    )
    db.add(row)
    db.flush()
    return row


def _open_filled_order(
    db: Session,
    now: datetime,
    *,
    order_id: str = "ord-1",
    stock_code: str = CODE,
    price: str = "10.0000",
    quantity: int = 100,
) -> tuple[PaperOrder, PaperFill]:
    """Reserve, authorize and fill one buy order through the public primitives."""
    order = _order(db, now, order_id=order_id, stock_code=stock_code, quantity=quantity)
    _authorization(db, order, now)
    risk_id, quote_id = _evidence(db, order, now)
    ledger.reserve_order(db, order, now=now)
    fill = ledger.record_fill(
        db,
        order,
        price=Decimal(price),
        quote_id=quote_id,
        risk_check_id=risk_id,
        now=now,
    )
    db.commit()
    return order, fill


# ---------------------------------------------------------------------------
# Step 1: reservations are not spending, improved fills release surplus
# ---------------------------------------------------------------------------


def test_reservation_is_not_cash_spending(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)

    reservation = ledger.reserve_order(db, order, now=now)
    db.commit()

    assert reservation.cash_reserved == Decimal("1005.0100")
    assert reservation.shares_reserved == 0
    assert reservation.status == "active"
    # A freeze is not a cash flow and does not reduce account cash.
    assert db.query(PaperCashEvent).count() == 0
    account = db.query(PaperAccount).one()
    assert account.cash == Decimal("1000000.0000")
    assert account.revision == 1
    assert db.query(PaperFill).count() == 0

    facts = ledger.read_account_facts(db, now=now)
    assert facts.cash == Decimal("1000000.0000")
    assert facts.active_reservations == {"ord-1": Decimal("1005.0100")}
    available = facts.cash - sum(facts.active_reservations.values(), Decimal("0.0000"))
    assert available == Decimal("998994.9900")

    event = db.query(PaperOrderEvent).filter_by(event_type="activated").one()
    assert event.detail_json["reservation"] == "created"
    assert event.detail_json["cash_reserved"] == "1005.0100"


def test_improved_fill_releases_surplus(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)
    _authorization(db, order, now)
    risk_id, quote_id = _evidence(db, order, now)
    reservation = ledger.reserve_order(db, order, now=now)
    assert reservation.cash_reserved == Decimal("1005.0100")

    fill = ledger.record_fill(
        db,
        order,
        price=Decimal("9.9000"),
        quote_id=quote_id,
        risk_check_id=risk_id,
        now=now,
    )
    db.commit()

    assert fill.price == Decimal("9.9000")
    assert fill.quantity == 100
    assert fill.commission == Decimal("5.0000")
    assert fill.transfer_fee == Decimal("0.0099")
    assert fill.ledger_seq == 1
    # 1,000,000 - 990.0000 notional - 5.0099 fees
    assert db.query(PaperAccount).one().cash == Decimal("999004.9901")

    released = db.query(PaperOrderReservation).filter_by(order_id=order.order_id).one()
    assert released.status == "released"
    assert released.cash_reserved == Decimal("1005.0100")
    facts = ledger.read_account_facts(db, now=now)
    assert facts.active_reservations == {}
    assert facts.cash - sum(facts.active_reservations.values(), Decimal("0.0000")) == Decimal(
        "999004.9901"
    )

    # Buy notional and fees are separate cash events; the freeze never writes one.
    cash = {row.event_type: row.amount for row in db.query(PaperCashEvent).all()}
    assert cash == {"buy": Decimal("-990.0000"), "fee": Decimal("-5.0099")}
    assert db.query(PaperCashEvent).count() == 2

    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    assert position.quantity == 100
    assert position.pending_quantity == 0
    assert position.total_cost == Decimal("990.0000")
    assert position.avg_cost == Decimal("9.9000")

    assert db.query(PaperOrderAuthorization).one().status == "consumed"
    assert db.query(PaperOrder).one().status == "filled"
    event_types = {row.event_type for row in db.query(PaperOrderEvent).all()}
    assert {"activated", "authorization_consumed", "filled", "reservation_released"} <= event_types

    state = ledger.replay_paper_ledger(db)
    assert state.cash == Decimal("999004.9901")
    assert state.listed_quantities == {CODE: 100}
    assert state.total_costs == {CODE: Decimal("990.0000")}
    assert state.reservations == {}
    assert ledger.audit_paper_ledger(db).ok


# ---------------------------------------------------------------------------
# Step 1/4: unified ledger replay (fills + corporate stages, cash only once)
# ---------------------------------------------------------------------------


def test_replay_merges_fills_and_corporate_stages_once(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    account = _account(db, cash="999094.9900")
    account.ledger_seq = 3
    _entitlement(db, receivable="0.0000")
    _corporate_event(
        db,
        "div-1",
        stage="ex_date_receivable",
        ledger_seq=1,
        cash_amount="100.0000",
    )
    order = _order(db, now, order_id="ord-fill", status="filled")
    db.add(
        PaperFill(
            order_id=order.order_id,
            fill_seq=1,
            trade_date=TODAY.isoformat(),
            price=Decimal("10.0000"),
            quantity=100,
            commission=Decimal("5.0000"),
            stamp_tax=Decimal("0.0000"),
            transfer_fee=Decimal("0.0100"),
            ledger_seq=2,
        )
    )
    _cash_event(db, 1, "buy", "-1000.0000")
    _cash_event(db, 2, "fee", "-5.0100")
    dividend = _cash_event(db, 3, "dividend", "100.0000")
    _corporate_event(
        db,
        "div-1",
        stage="cash_settled",
        ledger_seq=3,
        cash_amount="100.0000",
        cash_event_id=dividend.id,
    )
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    db.commit()

    state = ledger.replay_paper_ledger(db)
    # Cash is rebuilt from cash events only; the settled corporate event is
    # linked to the dividend event and must not add the 100 a second time.
    assert state.cash == Decimal("999094.9900")
    assert state.receivable == Decimal("0.0000")
    assert state.listed_quantities == {CODE: 100}
    assert state.pending_quantities == {}
    assert state.total_costs == {CODE: Decimal("1000.0000")}
    assert state.last_ledger_seq == 3

    audit = ledger.audit_paper_ledger(db)
    assert audit.ok, audit.differences


def test_pending_only_position_keeps_cost_pool(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    # The buy filled the previous session, so today's sell is T+1 eligible.
    _, buy_fill = _open_filled_order(
        db, now - timedelta(days=1), order_id="buy-1"
    )
    assert buy_fill.ledger_seq == 1

    _entitlement(db, receivable="0.0000", pending_shares=100)
    _corporate_event(
        db,
        "div-1",
        stage="ex_date_receivable",
        ledger_seq=2,
        shares_delta=100,
    )
    account = db.query(PaperAccount).one()
    account.ledger_seq = 2
    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    position.pending_quantity = 100
    position.avg_cost = Decimal("5.0000")
    db.commit()

    sell = _order(
        db, now, order_id="sell-1", side="sell", quantity=100, limit_price="12.0000"
    )
    _authorization(db, sell, now)
    risk_id, quote_id = _evidence(db, sell, now)
    ledger.reserve_order(db, sell, now=now)
    ledger.record_fill(
        db,
        sell,
        price=Decimal("12.0000"),
        quote_id=quote_id,
        risk_check_id=risk_id,
        now=now,
    )
    db.commit()

    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    # All listed shares are gone, but pending bonus shares keep the cost pool.
    assert position.quantity == 0
    assert position.pending_quantity == 100
    assert position.total_cost == Decimal("500.0000")
    assert position.avg_cost == Decimal("5.0000")

    state = ledger.replay_paper_ledger(db)
    assert state.listed_quantities.get(CODE, 0) == 0
    assert state.pending_quantities == {CODE: 100}
    assert state.total_costs == {CODE: Decimal("500.0000")}

    facts = ledger.read_account_facts(db, now=now)
    assert facts.listed_positions[CODE].listed_quantity == 0
    assert facts.listed_positions[CODE].pending_quantity == 100
    assert facts.pending_positions == {CODE: 100}
    assert facts.cost_pool == {CODE: Decimal("500.0000")}
    assert ledger.audit_paper_ledger(db).ok


def test_legacy_daily_partial_sale_matches_unified_replay(paper_db):
    """A legal legacy cost basis must audit cleanly against event replay."""
    from app.agent_runtime.paper import service
    from app.agent_runtime.paper.rules import Bar

    db = paper_db
    account = _account(db)

    def daily_order(order_id: str, side: str, quantity: int, price: str) -> PaperOrder:
        order = PaperOrder(
            order_id=order_id,
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            order_type="limit",
            stock_code=CODE,
            side=side,
            quantity=quantity,
            limit_price=Decimal(price),
            status="approved",
            target_trade_date=TODAY.isoformat(),
        )
        db.add(order)
        db.commit()
        return order

    def bar(price: float) -> Bar:
        return Bar(
            date=TODAY.isoformat(),
            open=price,
            high=price,
            low=price,
            close=price,
        )

    # 100 @1.0000 + 100 @1.0001 -> 200.0100 cost over 200 shares; the legacy
    # average is rounded to 1.0001, which must not become the sold cost basis.
    buy_one = daily_order("legacy-buy-1", "buy", 100, "1.0000")
    service._fill_order(db, account, buy_one, bar(1.0), 1.0, {})
    buy_two = daily_order("legacy-buy-2", "buy", 100, "1.0001")
    service._fill_order(db, account, buy_two, bar(1.0001), 1.0001, {})
    sell = daily_order("legacy-sell", "sell", 150, "1.0002")
    service._fill_order(db, account, sell, bar(1.0002), 1.0002, {})
    db.commit()

    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    assert position.quantity == 50
    # 200.0100 × 150 / 200 = 150.0075 sold; 50.0025 remains.
    assert position.total_cost == Decimal("50.0025")
    audit = ledger.audit_paper_ledger(db)
    assert audit.ok, audit.differences


# ---------------------------------------------------------------------------
# Step 1/4: atomicity, provider isolation and audit drift
# ---------------------------------------------------------------------------


def test_fill_exception_rolls_back_every_projection(paper_db, paper_clock, monkeypatch):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)
    _authorization(db, order, now)
    risk_id, quote_id = _evidence(db, order, now)
    ledger.reserve_order(db, order, now=now)
    db.flush()

    def explode(*args, **kwargs):
        raise RuntimeError("injected failure after fill flush")

    # The production primitive flushes the fill row before applying the
    # position/cash projections; the injected failure must leave nothing behind.
    monkeypatch.setattr(ledger, "_apply_position_fill", explode)
    with pytest.raises(RuntimeError, match="after fill flush"):
        ledger.record_fill(
            db,
            order,
            price=Decimal("9.9000"),
            quote_id=quote_id,
            risk_check_id=risk_id,
            now=now,
        )
    db.rollback()

    with Session(db.bind) as other:
        assert other.query(PaperFill).count() == 0
        assert other.query(PaperCashEvent).count() == 0
        assert other.query(PaperOrderReservation).count() == 0
        assert other.query(PaperOrderEvent).count() == 0
        account = other.query(PaperAccount).one()
        assert account.cash == Decimal("1000000.0000")
        assert account.revision == 0
        assert account.ledger_seq == 0
        assert other.query(PaperOrder).one().status == "open"
        assert other.query(PaperOrderAuthorization).one().status == "active"


def test_replay_needs_no_provider(paper_db, paper_clock, monkeypatch):
    db, now = paper_db, paper_clock()
    _account(db)
    _open_filled_order(db, now, price="9.9000")

    def no_network(*args, **kwargs):
        raise AssertionError("replay must not reach a provider")

    from app.agent_runtime.paper import evidence
    from app.services.realtime_service import realtime_service

    monkeypatch.setattr(evidence, "load_execution_facts", no_network)
    monkeypatch.setattr(realtime_service, "fetch_quotes", no_network)

    state = ledger.replay_paper_ledger(db)
    assert state.cash == Decimal("999004.9901")
    audit = ledger.audit_paper_ledger(db)
    assert audit.ok, audit.differences


def test_audit_detects_cash_share_and_reservation_drift(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    _open_filled_order(db, now, order_id="filled-1")
    _entitlement(db, receivable="0.0000")

    open_order = _order(db, now, order_id="open-1", stock_code=OTHER)
    ledger.reserve_order(db, open_order, now=now)
    db.commit()
    assert ledger.audit_paper_ledger(db).ok

    def audit_after(mutate):
        mutate()
        db.flush()
        result = ledger.audit_paper_ledger(db)
        db.rollback()
        return result

    cash_drift = audit_after(
        lambda: setattr(db.query(PaperAccount).one(), "cash", Decimal("999005.9901"))
    )
    assert cash_drift.ok is False
    assert any(item.startswith("cash") for item in cash_drift.differences)

    share_drift = audit_after(
        lambda: setattr(db.query(PaperPosition).one(), "quantity", 101)
    )
    assert share_drift.ok is False
    assert any(item.startswith("quantity") for item in share_drift.differences)

    reservation_drift = audit_after(
        lambda: setattr(
            db.query(PaperOrderReservation).filter_by(order_id="open-1").one(),
            "cash_reserved",
            Decimal("1005.0101"),
        )
    )
    assert reservation_drift.ok is False
    assert any(item.startswith("reservation") for item in reservation_drift.differences)

    share_freeze_drift = audit_after(
        lambda: setattr(
            db.query(PaperOrderReservation).filter_by(order_id="open-1").one(),
            "shares_reserved",
            1,
        )
    )
    assert share_freeze_drift.ok is False
    assert any(
        item.startswith("reservation_shares")
        for item in share_freeze_drift.differences
    )

    cost_drift = audit_after(
        lambda: setattr(
            db.query(PaperPosition).one(),
            "total_cost",
            Decimal("990.0001"),
        )
    )
    assert cost_drift.ok is False
    assert any(item.startswith("cost") for item in cost_drift.differences)

    receivable_drift = audit_after(
        lambda: setattr(
            db.query(PaperCorporateEntitlement).one(),
            "receivable_cash",
            Decimal("1.0000"),
        )
    )
    assert receivable_drift.ok is False
    assert any(item.startswith("receivable") for item in receivable_drift.differences)

    assert ledger.audit_paper_ledger(db).ok


# ---------------------------------------------------------------------------
# Step 4: T+1 facts, authorization consumption and release idempotency
# ---------------------------------------------------------------------------


def test_audit_detects_missing_pending_only_position(paper_db):
    db = paper_db
    account = _account(db)
    _entitlement(db, receivable="0.0000")
    _corporate_event(
        db, "div-1", stage="ex_date_receivable", ledger_seq=1, shares_delta=100
    )
    account.ledger_seq = 1
    db.commit()
    # The event proves 100 pending shares but no materialized position exists.
    audit = ledger.audit_paper_ledger(db)
    assert audit.ok is False
    assert any(item.startswith("pending") for item in audit.differences)


def test_bought_today_uses_buy_fills_not_bonus_listing(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    _open_filled_order(db, now)
    _entitlement(db, receivable="0.0000", pending_shares=0)
    _corporate_event(
        db, "div-1", stage="ex_date_receivable", ledger_seq=2, shares_delta=100
    )
    _corporate_event(
        db, "div-1", stage="shares_listed", ledger_seq=3, shares_delta=100
    )
    account = db.query(PaperAccount).one()
    account.ledger_seq = 3
    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    position.quantity = 200
    position.pending_quantity = 0
    position.avg_cost = Decimal("5.0000")
    db.commit()

    facts = ledger.read_account_facts(db, now=now)
    # Only the same-day buy fill counts for T+1; listed bonus shares never do.
    assert facts.bought_today == {CODE: 100}
    assert facts.listed_positions[CODE].listed_quantity == 200

    state = ledger.replay_paper_ledger(db)
    assert state.listed_quantities == {CODE: 200}
    assert state.pending_quantities == {}
    assert ledger.audit_paper_ledger(db).ok

    next_day = now + timedelta(days=1)
    assert ledger.read_account_facts(db, now=next_day).bought_today == {}


def test_record_fill_requires_active_unconsumed_authorization(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)
    risk_id, quote_id = _evidence(db, order, now)
    ledger.reserve_order(db, order, now=now)

    def attempt():
        return ledger.record_fill(
            db,
            order,
            price=Decimal("9.9000"),
            quote_id=quote_id,
            risk_check_id=risk_id,
            now=now,
        )

    with pytest.raises(PaperOrderNotExecutable):
        attempt()

    auth = _authorization(
        db,
        order,
        now,
        params_fingerprint="not-the-order-fingerprint",
        expires_at=naive_utc(now) - timedelta(seconds=1),
    )
    with pytest.raises(PaperOrderNotExecutable):
        attempt()

    auth.status = "active"
    auth.expires_at = None
    db.commit()
    with pytest.raises(PaperOrderNotExecutable):
        attempt()

    auth.params_fingerprint = _fingerprint(order)
    db.commit()
    fill = attempt()
    db.commit()
    assert fill.order_id == order.order_id
    assert auth.status == "consumed"


def test_intraday_primitives_require_limit_price(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)

    buy = _order(db, now, order_id="no-limit-buy", limit_price=None)
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.reserve_order(db, buy, now=now)

    db.add(
        PaperPosition(
            stock_code=OTHER,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    db.commit()
    sell = _order(
        db,
        now,
        order_id="no-limit-sell",
        stock_code=OTHER,
        side="sell",
        limit_price=None,
    )
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.reserve_order(db, sell, now=now)


def test_record_fill_requires_limit_price(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)

    # Even a hand-built active reservation/authorization cannot bypass the
    # limit-price requirement at settlement.
    fill_order = _order(db, now, order_id="no-limit-fill", limit_price=None)
    risk_id, quote_id = _evidence(db, fill_order, now)
    db.add(
        PaperOrderReservation(
            order_id=fill_order.order_id,
            cash_reserved=Decimal("1005.0100"),
            shares_reserved=0,
            status="active",
        )
    )
    db.add(
        PaperOrderAuthorization(
            order_id=fill_order.order_id,
            authenticated_by="user",
            authorized_at=naive_utc(now),
            params_fingerprint="anything",
            source="manual",
            status="active",
        )
    )
    db.commit()
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.record_fill(
            db,
            fill_order,
            price=Decimal("9.9000"),
            quote_id=quote_id,
            risk_check_id=risk_id,
            now=now,
        )


def test_release_reservation_is_idempotent_and_revises_once(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)
    ledger.reserve_order(db, order, now=now)

    ledger.release_reservation(db, order, reason="cancelled", now=now)
    db.commit()
    account = db.query(PaperAccount).one()
    assert account.revision == 2
    assert ledger.read_account_facts(db, now=now).active_reservations == {}
    release_events = db.query(PaperOrderEvent).filter_by(event_type="reservation_released").all()
    assert len(release_events) == 1
    assert release_events[0].detail_json["reason"] == "cancelled"

    ledger.release_reservation(db, order, reason="cancelled", now=now)
    db.commit()
    assert db.query(PaperAccount).one().revision == 2
    assert db.query(PaperOrderEvent).filter_by(event_type="reservation_released").count() == 1


# ---------------------------------------------------------------------------
# Cleanup: ledger defence-in-depth and audit honesty
# ---------------------------------------------------------------------------


def test_record_fill_rejects_non_positive_limit_even_without_reserve(
    paper_db, paper_clock
):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now)
    _authorization(db, order, now)
    risk_id, quote_id = _evidence(db, order, now)

    # Simulates a caller that bypassed reserve_order and corrupted the limit.
    order.limit_price = Decimal("0")
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.record_fill(
            db,
            order,
            price=Decimal("0.0100"),
            quote_id=quote_id,
            risk_check_id=risk_id,
            now=now,
        )
    assert db.query(PaperFill).count() == 0


def test_record_fill_rejects_a_price_on_the_wrong_side_of_the_limit(
    paper_db, paper_clock
):
    db, now = paper_db, paper_clock()
    _account(db)

    buy = _order(
        db, now, order_id="buy-limit", stock_code=OTHER, limit_price="10.0000"
    )
    _authorization(db, buy, now)
    risk_id, quote_id = _evidence(db, buy, now)
    ledger.reserve_order(db, buy, now=now)
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.record_fill(
            db,
            buy,
            price=Decimal("10.5000"),
            quote_id=quote_id,
            risk_check_id=risk_id,
            now=now,
        )
    db.rollback()
    assert db.query(PaperFill).count() == 0

    # Build a real sellable position through the public buy path first.
    _, buy_fill = _open_filled_order(
        db, now - timedelta(days=1), order_id="buy-1"
    )

    sell = _order(
        db, now, order_id="sell-limit", side="sell", limit_price="12.0000"
    )
    _authorization(db, sell, now)
    sell_risk, sell_quote = _evidence(db, sell, now)
    ledger.reserve_order(db, sell, now=now)
    with pytest.raises(PaperOrderNotExecutable, match="limit price"):
        ledger.record_fill(
            db,
            sell,
            price=Decimal("11.9000"),
            quote_id=sell_quote,
            risk_check_id=sell_risk,
            now=now,
        )
    assert db.query(PaperFill).filter_by(order_id="sell-limit").count() == 0
    assert buy_fill.ledger_seq == 1


def test_unsequenced_fill_is_an_explicit_audit_blocker(paper_db, paper_clock):
    db, now = paper_db, paper_clock()
    _account(db)
    order = _order(db, now, status="filled")
    db.add(
        PaperFill(
            order_id=order.order_id,
            fill_seq=1,
            trade_date=TODAY.isoformat(),
            price=Decimal("10.0000"),
            quantity=100,
            commission=Decimal("5.0000"),
            stamp_tax=Decimal("0.0000"),
            transfer_fee=Decimal("0.0100"),
            ledger_seq=None,
        )
    )
    _cash_event(db, 1, "buy", "-1000.0000")
    _cash_event(db, 2, "fee", "-5.0100")
    db.commit()

    with pytest.raises(ledger.UnsequencedPaperFill):
        ledger.replay_paper_ledger(db)

    audit = ledger.audit_paper_ledger(db)
    assert audit.ok is False
    assert any(
        blocker.startswith("unsequenced_fill") for blocker in audit.blockers
    ), audit.blockers


def test_cost_for_sale_is_part_of_the_ledger_public_api():
    assert "cost_for_sale" in ledger.__all__
    assert ledger.cost_for_sale(Decimal("1000.0000"), 200, 100) == Decimal(
        "500.0000"
    )
