"""Company-action evidence, record-date entitlements and staged settlement.

Design 4 and 9.2/9.3.  Every case runs on the isolated file-backed SQLite
``paper_db`` fixture with injected metadata batches; nothing here reaches a
provider.  The bundle loader must reuse a same-day successful sync instead of
calling the network.
"""

from __future__ import annotations

import itertools
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from app.agent_runtime.paper import corporate_actions, ledger
from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    CorporateActionTerms,
    OrderIntent,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import PaperOrderNotExecutable
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperPosition,
    PaperQuoteEvidence,
    PaperRiskCheck,
)
from app.services.corporate_actions import store_metadata_batch
from app.services.market_data import naive_utc, store_action, store_security

SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = "sh.600000"
OTHER = "sh.600001"

RECORD = date(2026, 11, 10)
EX = date(2026, 11, 11)
LIST = date(2026, 11, 13)
PAY = date(2026, 11, 17)
BUY_DAY = date(2026, 11, 9)
LATE_PAY = date(2026, 11, 28)

_order_ids = itertools.count(1)


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def utc(day: date, hour: int = 1, minute: int = 30) -> datetime:
    """Aware UTC instant; 01:30 UTC is 09:30 Asia/Shanghai."""
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone.utc)


def _account(
    db: Session,
    *,
    cash: str = "1000000.0000",
    ledger_start: date | None = BUY_DAY,
) -> PaperAccount:
    start = None
    if ledger_start is not None:
        start = naive_utc(utc(ledger_start))
    row = PaperAccount(
        account_id="default",
        cash=Decimal(cash),
        initial_cash=Decimal("1000000.0000"),
        execution_mode="intraday_snapshot",
        ledger_seq=0,
        revision=0,
        ledger_start_at=start,
    )
    db.add(row)
    db.commit()
    return row


def _fingerprint(order: PaperOrder) -> str:
    return economic_fingerprint(
        OrderIntent(
            order.stock_code,
            order.side,
            order.quantity,
            Decimal(str(order.limit_price)),
        )
    )


def _fill(
    db: Session,
    *,
    code: str = CODE,
    side: str = "buy",
    quantity: int,
    price: str,
    now: datetime,
) -> PaperFill:
    """Create one real intraday fill (order, authorization, evidence, freeze)."""
    order_id = f"ca-{next(_order_ids)}"
    order = PaperOrder(
        order_id=order_id,
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=code,
        side=side,
        quantity=quantity,
        limit_price=Decimal(price),
        status="open",
        activated_at=naive_utc(now),
        trade_date=now.astimezone(SHANGHAI).date().isoformat(),
    )
    db.add(order)
    db.commit()
    authorization = PaperOrderAuthorization(
        order_id=order_id,
        authenticated_by="user",
        authorized_at=naive_utc(now),
        params_fingerprint=_fingerprint(order),
        source="manual",
        expires_at=None,
        status="active",
    )
    risk = PaperRiskCheck(
        check_id=f"risk-{order_id}",
        account_id="default",
        order_id=order_id,
        stage="fill",
        allowed=True,
        reason_code="allowed",
        input_json={"order_id": order_id},
        input_fingerprint=f"input-{order_id}",
        account_revision=0,
        rules_version="fixture",
        engine_version="fixture",
        policy_version="fixture",
        settings_version=0,
        checksum=f"risk-{order_id}",
    )
    quote = PaperQuoteEvidence(
        evidence_id=f"quote-{order_id}",
        stock_code=code,
        last_price=Decimal(price),
        previous_close=Decimal(price),
        volume_shares=100_000,
        market_at=naive_utc(now),
        received_at=naive_utc(now),
        source_id=f"fixture:{code}",
        vendor="fixture",
        fingerprint=f"fingerprint-{order_id}",
        status="ok",
    )
    db.add_all([authorization, risk, quote])
    db.commit()
    ledger.reserve_order(db, order, now=now)
    fill = ledger.record_fill(
        db,
        order,
        price=Decimal(price),
        quote_id=quote.id,
        risk_check_id=risk.id,
        now=now,
    )
    db.commit()
    return fill


def _reservation_order(
    db: Session,
    *,
    code: str = CODE,
    side: str = "sell",
    quantity: int,
    price: str = "9.0000",
) -> PaperOrder:
    """An order that is only ever used to test a freeze (never filled)."""
    order = PaperOrder(
        order_id=f"reserve-{next(_order_ids)}",
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=code,
        side=side,
        quantity=quantity,
        limit_price=Decimal(price),
        status="approved",
    )
    db.add(order)
    db.commit()
    return order


def _dividend_row(
    code: str = CODE,
    *,
    ex: date = EX,
    record: date = RECORD,
    plan: date | None = date(2026, 11, 2),
    pay: date | None = PAY,
    listing: date | None = LIST,
    cash: str = "0.1",
    stock_bonus: str = "0",
    reserve_bonus: str = "",
    **extra,
) -> dict:
    row = {
        "code": code,
        "dividOperateDate": ex.isoformat(),
        "dividRegistDate": record.isoformat(),
        "dividPlanDate": plan.isoformat() if plan else "",
        "dividPayDate": pay.isoformat() if pay else "",
        "dividStockMarketDate": listing.isoformat() if listing else "",
        "dividCashPsBeforeTax": cash,
        "dividCashPsAfterTax": cash,
        "dividStocksPs": stock_bonus,
        "dividReserveToStockPs": reserve_bonus,
    }
    row.update(extra)
    return row


def _factor_row(code: str = CODE, *, ex: date = EX, factor: str = "1.1") -> dict:
    return {
        "code": code,
        "dividOperateDate": ex.isoformat(),
        "backAdjustFactor": factor,
    }


def _coverage_window(db: Session, codes, now: datetime) -> tuple[date, date]:
    return corporate_actions.corporate_action_coverage_window(
        db, set(codes), now=now
    )


def _store_coverage(
    db: Session,
    code: str = CODE,
    *,
    now: datetime,
    dividends=(),
    factors=(),
    observed_at: datetime | None = None,
) -> None:
    """A complete same-day metadata response for both execution kinds."""
    start, end = _coverage_window(db, {code}, now)
    observed = naive_utc(observed_at if observed_at is not None else now)
    for kind, rows in (("dividend", list(dividends)), ("adjustment_factor", list(factors))):
        store_metadata_batch(
            db,
            code,
            kind,
            rows,
            start=start,
            end=end,
            provider="fixture",
            observed_at=observed,
        )
    db.commit()


def _load(db: Session, codes, now: datetime):
    return corporate_actions.load_corporate_action_bundle(db, set(codes), now=now)


def _settle(db: Session, bundle, now: datetime):
    result = corporate_actions.settle_corporate_actions(db, bundle, now=now)
    db.commit()
    return result


def _entitlement(db: Session, business_key: str | None = None) -> PaperCorporateEntitlement:
    query = db.query(PaperCorporateEntitlement)
    if business_key is not None:
        query = query.filter_by(business_key=business_key)
    return query.one()


def _entitlements(db: Session, *, stock_code: str | None = None) -> list[PaperCorporateEntitlement]:
    query = db.query(PaperCorporateEntitlement)
    if stock_code is not None:
        query = query.filter_by(stock_code=stock_code)
    return query.order_by(PaperCorporateEntitlement.id).all()


def _events(db: Session, stage: str | None = None):
    query = db.query(PaperCorporateActionEvent)
    if stage is not None:
        query = query.filter_by(stage=stage)
    return query.order_by(PaperCorporateActionEvent.ledger_seq).all()


def _position(db: Session, code: str = CODE) -> PaperPosition:
    return db.query(PaperPosition).filter_by(stock_code=code).one()


# ---------------------------------------------------------------------------
# Step 1: record-date ownership, cash and bonus settlement
# ---------------------------------------------------------------------------


def test_record_date_ownership_not_current_quantity(paper_db):
    """Record-date close decides; a buy on the ex-date never gets the old right."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))  # held over the record date
    _fill(db, quantity=500, price="10.0000", now=utc(RECORD))  # bought on the record date
    _fill(db, code=CODE, side="sell", quantity=400, price="10.0000", now=utc(RECORD, 2, 0))

    now = utc(EX)  # 09:30 Shanghai on the ex-date, before any new trade
    _store_coverage(
        db,
        now=now,
        dividends=[_dividend_row(pay=LATE_PAY, listing=None)],
    )

    bundle = _load(db, {CODE}, now)
    assert bundle.missing == frozenset()
    assert bundle.verified_empty == frozenset()
    result = _settle(db, bundle, now)
    assert result.blockers == []
    assert result.processed == 2  # entitlement + ex-date receivable

    entitlement = _entitlement(db)
    assert entitlement.eligible_quantity == 1100  # 1000 + 500 - 400
    assert entitlement.receivable_cash == Decimal("110.0000")
    ex_event = _events(db, "ex_date_receivable")[0]
    assert ex_event.cash_amount == Decimal("110.0000")

    # Any new trade on the ex-date comes after the corporate event and never
    # changes the record-date snapshot.
    ex_date_buy = _fill(db, quantity=300, price="10.0000", now=utc(EX, 2, 0))
    assert _position(db).quantity == 1400
    db.expire_all()
    assert _entitlement(db).eligible_quantity == 1100
    assert _entitlement(db).receivable_cash == Decimal("110.0000")
    assert ex_event.ledger_seq < ex_date_buy.ledger_seq
    assert ledger.audit_paper_ledger(db).ok


def test_first_buy_on_ex_date_has_no_old_right_and_no_history_gap(paper_db):
    """History that starts after the record date means zero entitlement, not a gap."""
    db = paper_db
    _account(db)
    # The first ever fill is on the ex-date; there is no position at record close.
    _fill(db, quantity=1000, price="10.0000", now=utc(EX, 2, 0))
    now = utc(EX, 3, 0)
    _store_coverage(db, now=now, dividends=[_dividend_row(pay=LATE_PAY, listing=None)])

    result = _settle(db, _load(db, {CODE}, now), now)
    assert result.processed == 0
    assert result.blockers == []
    assert db.query(PaperCorporateEntitlement).count() == 0


def test_first_buy_on_record_date_is_entitled(paper_db):
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(RECORD))
    now = utc(EX)
    _store_coverage(db, now=now, dividends=[_dividend_row(pay=LATE_PAY, listing=None)])

    result = _settle(db, _load(db, {CODE}, now), now)
    assert result.blockers == []
    assert _entitlement(db).eligible_quantity == 1000
    assert _entitlement(db).receivable_cash == Decimal("100.0000")


def test_first_buy_before_record_date_is_entitled(paper_db):
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    now = utc(EX)
    _store_coverage(db, now=now, dividends=[_dividend_row(pay=LATE_PAY, listing=None)])

    result = _settle(db, _load(db, {CODE}, now), now)
    assert result.blockers == []
    assert _entitlement(db).eligible_quantity == 1000


def test_cash_entitlement_then_payment_is_equity_neutral(paper_db):
    """1000 x 0.1 -> 100 receivable; payment moves receivable into cash once."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    cash_after_buy = db.query(PaperAccount).one().cash

    ex_now = utc(EX)
    _store_coverage(db, now=ex_now, dividends=[_dividend_row(listing=None)])
    result = _settle(db, _load(db, {CODE}, ex_now), ex_now)
    assert result.blockers == []

    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("100.0000")
    assert db.query(PaperAccount).one().cash == cash_after_buy
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0
    # An unsettled receivable blocks changing back to the daily_open mode.
    assert any(
        "corporate_action_receivable_unsettled" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )
    equity_before = cash_after_buy + entitlement.receivable_cash

    pay_now = utc(PAY)
    _store_coverage(db, now=pay_now, dividends=[_dividend_row(listing=None)])
    result = _settle(db, _load(db, {CODE}, pay_now), pay_now)
    assert result.blockers == []
    assert result.processed == 1  # cash_settled only

    db.expire_all()
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("0.0000")
    assert db.query(PaperAccount).one().cash == cash_after_buy + Decimal("100.0000")
    equity_after = db.query(PaperAccount).one().cash + entitlement.receivable_cash
    assert equity_after == equity_before

    dividend_events = db.query(PaperCashEvent).filter_by(event_type="dividend").all()
    assert len(dividend_events) == 1
    assert dividend_events[0].amount == Decimal("100.0000")
    settled = _events(db, "cash_settled")
    assert len(settled) == 1
    assert settled[0].cash_amount == Decimal("100.0000")
    assert settled[0].cash_event_id == dividend_events[0].id
    assert not any(
        "corporate_action_receivable_unsettled" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )
    assert ledger.audit_paper_ledger(db).ok


def test_integer_bonus_listing_and_cost_pool(paper_db):
    """10-for-2: 200 pending, not sellable before listing, cost pool unchanged."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    ex_now = utc(EX)
    _store_coverage(
        db,
        now=ex_now,
        dividends=[
            _dividend_row(cash="0", stock_bonus="0.2", pay=None, listing=LIST)
        ],
    )
    _settle(db, _load(db, {CODE}, ex_now), ex_now)

    entitlement = _entitlement(db)
    assert entitlement.pending_shares == 200
    position = _position(db)
    assert position.quantity == 1000
    assert position.pending_quantity == 200
    assert position.total_cost == Decimal("10000.0000")  # bonus never changes cost
    assert position.avg_cost == Decimal("8.3333")
    assert any(
        "corporate_action_shares_pending" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )

    # The pending 200 cannot be sold yet, even though 1000 listed shares can.
    with pytest.raises(PaperOrderNotExecutable, match="sellable shares"):
        ledger.reserve_order(
            db, _reservation_order(db, quantity=1001), now=utc(EX, 2, 0)
        )

    # Sell all listed shares; the pending-only position must survive.
    _fill(db, side="sell", quantity=1000, price="9.0000", now=utc(date(2026, 11, 12)))
    position = _position(db)
    assert position.quantity == 0
    assert position.pending_quantity == 200
    assert position.total_cost == Decimal("1666.6667")
    assert position.avg_cost == Decimal("8.3333")

    listing_now = utc(LIST)
    _store_coverage(
        db,
        now=listing_now,
        dividends=[
            _dividend_row(cash="0", stock_bonus="0.2", pay=None, listing=LIST)
        ],
    )
    _settle(db, _load(db, {CODE}, listing_now), listing_now)

    db.expire_all()
    position = _position(db)
    assert position.quantity == 200
    assert position.pending_quantity == 0
    assert position.total_cost == Decimal("1666.6667")  # cost pool unchanged
    assert position.avg_cost == Decimal("8.3333")
    assert not any(
        "corporate_action_shares_pending" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )

    reservation = ledger.reserve_order(
        db, _reservation_order(db, quantity=200), now=utc(LIST, 2, 0)
    )
    assert reservation.shares_reserved == 200
    db.commit()
    assert ledger.audit_paper_ledger(db).ok


# ---------------------------------------------------------------------------
# Step 1: coverage evidence semantics
# ---------------------------------------------------------------------------


def test_missing_coverage_differs_from_verified_empty(paper_db, monkeypatch):
    """A missing sync is a blocker; a complete empty response is normal."""
    db = paper_db
    _account(db)
    calls: list[str] = []

    def unavailable_sync(session, code, start, end):
        calls.append(code)
        return {"stock_code": code, "metadata_batch_ids": []}

    monkeypatch.setattr(corporate_actions, "sync_corporate_metadata", unavailable_sync)

    now = utc(PAY)
    # Yesterday's successful response is not today's evidence.
    _store_coverage(db, now=now, observed_at=utc(PAY - timedelta(days=1)))
    bundle = _load(db, {CODE, OTHER}, now)
    assert CODE in bundle.missing and OTHER in bundle.missing
    assert bundle.verified_empty == frozenset()
    assert bundle.covered == frozenset()
    assert set(calls) == {CODE, OTHER}

    # Today's complete empty response proves "no action" for CODE.
    calls.clear()
    _store_coverage(db, now=now)
    bundle = _load(db, {CODE, OTHER}, now)
    assert CODE in bundle.covered
    assert CODE in bundle.verified_empty
    assert CODE not in bundle.missing
    assert OTHER in bundle.missing
    assert OTHER not in bundle.verified_empty
    assert calls == [OTHER]  # the same-day response was reused

    result = _settle(db, bundle, now)
    assert result.processed == 0
    assert any(f"corporate_action_coverage_missing:{OTHER}" == blocker for blocker in result.blockers)
    assert not any(CODE in blocker for blocker in result.blockers)
    assert db.query(PaperCorporateEntitlement).count() == 0
    assert db.query(PaperCorporateActionEvent).count() == 0
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0


# ---------------------------------------------------------------------------
# Step 4: restart, source revisions, unresolved actions, atomicity, evidence
# ---------------------------------------------------------------------------


def test_restart_catches_up_due_phases_without_fill(paper_db):
    """A restart completes pay/listing phases from evidence; it invents no trade."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    cash_after_buy = db.query(PaperAccount).one().cash
    fills_before = db.query(PaperFill).count()

    ex_now = utc(EX)
    _store_coverage(
        db,
        now=ex_now,
        dividends=[_dividend_row(stock_bonus="0.2", listing=LIST)],
    )
    first = _settle(db, _load(db, {CODE}, ex_now), ex_now)
    assert first.blockers == []
    # Two action components: cash_dividend and bonus, each entitlement + ex-date.
    assert first.processed == 4
    assert db.query(PaperFill).count() == fills_before

    pay_now = utc(PAY)
    _store_coverage(
        db,
        now=pay_now,
        dividends=[_dividend_row(stock_bonus="0.2", listing=LIST)],
    )
    with Session(db.bind) as restarted:
        bundle = _load(restarted, {CODE}, pay_now)
        result = corporate_actions.settle_corporate_actions(
            restarted, bundle, now=pay_now
        )
        restarted.commit()

    assert result.blockers == []
    assert result.processed == 2  # cash_settled + shares_listed
    assert db.query(PaperFill).count() == fills_before  # no fabricated fill

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.cash == cash_after_buy + Decimal("100.0000")
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 1

    cash_settled = _events(db, "cash_settled")
    shares_listed = _events(db, "shares_listed")
    assert len(cash_settled) == 1 and len(shares_listed) == 1
    assert cash_settled[0].effective_date == PAY
    assert cash_settled[0].recorded_at == naive_utc(pay_now)
    assert shares_listed[0].effective_date == LIST
    assert shares_listed[0].recorded_at == naive_utc(pay_now)

    entitlement = _entitlements(db)
    assert len(entitlement) == 2  # cash_dividend + bonus
    assert sum(row.receivable_cash for row in entitlement) == Decimal("0.0000")
    assert sum(row.pending_shares for row in entitlement) == 0
    position = _position(db)
    assert position.quantity == 1200
    assert position.pending_quantity == 0
    assert position.total_cost == Decimal("10000.0000")
    assert position.avg_cost == Decimal("8.3333")
    assert ledger.audit_paper_ledger(db).ok


def test_source_revision_is_not_new_entitlement(paper_db):
    """A changed upstream checksum with the same terms must not pay twice."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    ex_now = utc(EX)
    _store_coverage(db, now=ex_now, dividends=[_dividend_row(listing=None)])
    _settle(db, _load(db, {CODE}, ex_now), ex_now)
    first_key = _entitlement(db).business_key
    assert _entitlement(db).receivable_cash == Decimal("100.0000")

    # Same economic terms, new response/checksum (e.g. an after-tax column).
    revised_now = utc(EX, 3, 30)
    _store_coverage(
        db,
        now=revised_now,
        dividends=[
            _dividend_row(listing=None, dividCashPsAfterTax="0.09")
        ],
    )
    result = _settle(db, _load(db, {CODE}, revised_now), revised_now)
    assert result.blockers == []
    assert db.query(PaperCorporateEntitlement).count() == 1
    entitlement = _entitlement(db, first_key)
    assert entitlement.receivable_cash == Decimal("100.0000")
    assert len(_events(db, "ex_date_receivable")) == 1
    revisions = (entitlement.detail_json or {}).get("source_revisions") or []
    assert len(revisions) >= 2
    assert len({revision["checksum"] for revision in revisions}) >= 2

    pay_now = utc(PAY)
    _store_coverage(db, now=pay_now, dividends=[_dividend_row(listing=None)])
    _settle(db, _load(db, {CODE}, pay_now), pay_now)

    db.expire_all()
    assert _entitlement(db).receivable_cash == Decimal("0.0000")
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 1
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").one().amount == Decimal(
        "100.0000"
    )
    assert ledger.audit_paper_ledger(db).ok


def test_fractional_or_corrected_action_blocks_account(paper_db):
    """Fractional allocations and post-booking corrections stop the account."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    _fill(db, code=OTHER, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    ex_now = utc(EX)
    _store_coverage(
        db,
        now=ex_now,
        dividends=[
            _dividend_row(
                code=CODE,
                cash="0",
                stock_bonus="0.3333",
                pay=None,
                listing=LIST,
            )
        ],
    )
    result = _settle(db, _load(db, {CODE}, ex_now), ex_now)
    assert result.blockers
    assert any("fractional_bonus_allocation" in blocker for blocker in result.blockers)
    entitlement = _entitlement(db)
    assert entitlement.status == "unresolved"
    assert _events(db, "ex_date_receivable") == []
    assert _position(db).pending_quantity == 0
    assert any(
        "fractional_bonus_allocation" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )

    # A booked cash dividend cannot silently change its amount.
    _store_coverage(db, code=OTHER, now=ex_now, dividends=[_dividend_row(code=OTHER, listing=None)])
    _settle(db, _load(db, {OTHER}, ex_now), ex_now)
    booked = db.query(PaperCorporateEntitlement).filter_by(stock_code=OTHER).one()
    assert booked.receivable_cash == Decimal("100.0000")

    revised_now = utc(EX, 3, 30)
    _store_coverage(
        db,
        code=OTHER,
        now=revised_now,
        dividends=[_dividend_row(code=OTHER, cash="0.2", listing=None)],
    )
    result = _settle(db, _load(db, {OTHER}, revised_now), revised_now)
    assert any("terms_corrected_after_booking" in blocker for blocker in result.blockers)
    db.expire_all()
    booked = db.query(PaperCorporateEntitlement).filter_by(stock_code=OTHER).one()
    assert booked.status == "unresolved"
    assert booked.receivable_cash == Decimal("100.0000")  # never guessed upward
    assert len(_events(db, "ex_date_receivable")) == 1  # the CODE fractional row wrote none

    blockers = corporate_actions.corporate_action_blockers(db)
    assert any("fractional_bonus_allocation" in blocker for blocker in blockers)
    assert any("terms_corrected_after_booking" in blocker for blocker in blockers)


def test_date_revision_after_payment_does_not_pay_twice(paper_db):
    """Changing the dates after payment must not book a second dividend."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    pay_now = utc(PAY)
    _store_coverage(db, now=pay_now, dividends=[_dividend_row(listing=None)])
    first = _settle(db, _load(db, {CODE}, pay_now), pay_now)
    assert first.blockers == []
    cash_after_payment = db.query(PaperAccount).one().cash
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 1

    revised_day = date(2026, 11, 18)
    revised_now = utc(revised_day)
    _store_coverage(
        db,
        now=revised_now,
        dividends=[
            _dividend_row(
                ex=date(2026, 11, 12),
                pay=revised_day,
                listing=None,
            )
        ],
    )
    result = _settle(db, _load(db, {CODE}, revised_now), revised_now)
    assert result.processed == 0
    assert any("terms_revised_or_missing" in blocker for blocker in result.blockers)

    db.expire_all()
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 1
    assert db.query(PaperAccount).one().cash == cash_after_payment
    entitlements = _entitlements(db)
    assert len(entitlements) == 1
    assert entitlements[0].status == "unresolved"


def test_date_revision_before_payment_does_not_stack_receivable(paper_db):
    """A pre-payment date revision must not leave the old receivable plus a new payment."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    ex_now = utc(EX)
    _store_coverage(db, now=ex_now, dividends=[_dividend_row(listing=None)])
    _settle(db, _load(db, {CODE}, ex_now), ex_now)
    assert _entitlement(db).receivable_cash == Decimal("100.0000")

    revised_now = utc(date(2026, 11, 12))
    _store_coverage(
        db,
        now=revised_now,
        dividends=[
            _dividend_row(
                ex=date(2026, 11, 12),
                pay=date(2026, 11, 18),
                listing=None,
            )
        ],
    )
    result = _settle(db, _load(db, {CODE}, revised_now), revised_now)
    assert result.processed == 0
    assert result.blockers

    db.expire_all()
    entitlements = _entitlements(db)
    assert len(entitlements) == 1  # the revised key never booked a second entitlement
    assert entitlements[0].status == "unresolved"
    assert entitlements[0].receivable_cash == Decimal("100.0000")
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0


def test_observation_conflict_prevents_new_term_settlement(paper_db):
    """Any evidence conflict freezes the whole round; no new term or cash moves."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    now = utc(date(2026, 11, 12))
    _store_coverage(db, now=now, dividends=[_dividend_row(pay=LATE_PAY, listing=None)])
    store_action(
        db,
        CODE,
        "dividend",
        _dividend_row(ex=date(2026, 11, 12), pay=LATE_PAY, listing=None),
        provider="fixture",
        effective_date=date(2026, 11, 12),
        announced_at=naive_utc(datetime(2026, 11, 3, tzinfo=timezone.utc)),
        observed_at=naive_utc(now),
    )
    db.commit()
    cash_before = db.query(PaperAccount).one().cash

    bundle = _load(db, {CODE}, now)
    assert any("evidence_conflict" in reason for reason in bundle.unresolved_reasons)
    result = _settle(db, bundle, now)
    assert result.processed == 0
    assert result.blockers
    assert db.query(PaperCorporateEntitlement).count() == 0
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0
    assert db.query(PaperAccount).one().cash == cash_before


def test_settlement_failure_is_atomic(paper_db, monkeypatch):
    """A failure after a partial write leaves no entitlement, event or cash."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    cash_before = db.query(PaperAccount).one().cash
    revision_before = db.query(PaperAccount).one().revision
    ledger_seq_before = db.query(PaperAccount).one().ledger_seq
    fills_before = db.query(PaperFill).count()

    now = utc(PAY)  # entitlement, ex-date and cash phases are all due
    _store_coverage(db, now=now, dividends=[_dividend_row(listing=None)])

    original = corporate_actions._write_dividend_cash

    def explode(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("injected failure after the dividend cash write")

    monkeypatch.setattr(corporate_actions, "_write_dividend_cash", explode)
    with pytest.raises(RuntimeError, match="after the dividend cash write"):
        corporate_actions.settle_corporate_actions(
            db, _load(db, {CODE}, now), now=now
        )
    db.rollback()

    with Session(db.bind) as fresh:
        assert fresh.query(PaperCorporateEntitlement).count() == 0
        assert fresh.query(PaperCorporateActionEvent).count() == 0
        assert fresh.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0
        assert fresh.query(PaperFill).count() == fills_before
        account = fresh.query(PaperAccount).one()
        assert account.cash == cash_before
        assert account.revision == revision_before
        assert account.ledger_seq == ledger_seq_before
        assert fresh.query(PaperPosition).one().quantity == 1000


def test_unknown_announcement_is_not_implemented_evidence(paper_db):
    """A derived announcement time or a plan alone never authorizes settlement."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    _fill(db, code=OTHER, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    now = utc(EX)
    # CODE has complete empty metadata; only a CorporateActionObservation with
    # a derived/announcement timestamp exists.  That is not implemented terms.
    _store_coverage(db, code=CODE, now=now)
    store_action(
        db,
        CODE,
        "dividend",
        _dividend_row(),
        provider="fixture",
        effective_date=EX,
        announced_at=naive_utc(datetime(2026, 11, 2, tzinfo=timezone.utc)),
        observed_at=naive_utc(now),
    )
    # OTHER only has a distribution plan: no implementation announcement.
    _store_coverage(
        db,
        code=OTHER,
        now=now,
        dividends=[
            _dividend_row(
                code=OTHER,
                plan=None,
                listing=None,
                dividPreNoticeDate="2026-11-01",
            )
        ],
    )
    db.commit()

    bundle = _load(db, {CODE, OTHER}, now)
    assert CODE not in bundle.verified_empty
    assert OTHER not in bundle.verified_empty
    assert any(
        "corporate_action_evidence_conflict:" + CODE in reason
        for reason in bundle.unresolved_reasons
    )
    assert any(
        "implementation_announcement_missing" in reason
        for reason in bundle.unresolved_reasons
    )

    result = _settle(db, bundle, now)
    assert result.blockers
    assert any("evidence_conflict" in blocker for blocker in result.blockers)
    assert any("implementation_announcement_missing" in blocker for blocker in result.blockers)
    assert db.query(PaperCorporateEntitlement).count() == 0
    assert db.query(PaperCorporateActionEvent).count() == 0
    assert db.query(PaperCashEvent).filter_by(event_type="dividend").count() == 0
    assert any(
        "implementation_announcement_missing" in blocker
        for blocker in corporate_actions.corporate_action_blockers(db)
    )


def test_implementation_announcement_uses_plan_date_not_announce_date(paper_db):
    """With both fields present, only dividPlanDate is implementation evidence."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    now = utc(EX)
    _store_coverage(
        db,
        now=now,
        dividends=[
            _dividend_row(
                pay=LATE_PAY,
                listing=None,
                plan=date(2026, 11, 2),  # dividPlanDate: implementation announcement
                dividPlanAnnounceDate="2026-11-01",  # plan/proposal announcement
            )
        ],
    )
    result = _settle(db, _load(db, {CODE}, now), now)
    assert result.blockers == []

    # 2026-11-02 00:00 Asia/Shanghai -> 2026-11-01 16:00 naive UTC.
    assert _entitlement(db).announced_at == datetime(2026, 11, 1, 16, 0)


def test_plan_announcement_alone_is_not_implementation_evidence(paper_db):
    """dividPlanAnnounceDate without dividPlanDate never authorizes settlement."""
    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    now = utc(EX)
    _store_coverage(
        db,
        now=now,
        dividends=[
            _dividend_row(
                pay=LATE_PAY,
                listing=None,
                plan=None,  # no dividPlanDate
                dividPlanAnnounceDate="2026-11-01",
            )
        ],
    )
    bundle = _load(db, {CODE}, now)
    assert any(
        "implementation_announcement_missing" in reason
        for reason in bundle.unresolved_reasons
    )
    result = _settle(db, bundle, now)
    assert result.processed == 0
    assert any(
        "implementation_announcement_missing" in blocker
        for blocker in result.blockers
    )
    assert db.query(PaperCorporateEntitlement).count() == 0


def test_delisting_evidence_blocks_account(paper_db):
    """Delisting settlement is outside the first version: fail closed, not guess."""
    db = paper_db
    _account(db)
    now = utc(EX)
    _store_coverage(db, now=now)
    store_security(
        db,
        {
            "stock_code": CODE,
            "name": "fixture",
            "status": "listed",
            "listed_on": "2020-01-01",
            "delisted_on": EX.isoformat(),
            "effective_date": BUY_DAY.isoformat(),
        },
        provider="fixture",
        observed_at=naive_utc(now),
    )
    db.commit()

    bundle = _load(db, {CODE}, now)
    assert CODE not in bundle.verified_empty
    assert any("delisting" in reason for reason in bundle.unresolved_reasons)
    result = _settle(db, bundle, now)
    assert any("delisting" in blocker for blocker in result.blockers)


def test_unsupported_factor_action_blocks_account(paper_db):
    """A factor-only ex-date (rights issue/swap) is not guessed away."""
    db = paper_db
    _account(db)
    now = utc(EX)
    _store_coverage(db, now=now, factors=[_factor_row()])  # no dividend terms
    bundle = _load(db, {CODE}, now)
    assert CODE not in bundle.verified_empty
    assert any(
        "corporate_action_unsupported:" + CODE in reason
        for reason in bundle.unresolved_reasons
    )
    result = _settle(db, bundle, now)
    assert any(
        "corporate_action_unsupported:" + CODE in blocker
        for blocker in result.blockers
    )
    assert db.query(PaperCorporateEntitlement).count() == 0


def test_settlement_requires_recorded_ledger_start(paper_db):
    """No money is written before the engine start is recorded."""
    db = paper_db
    _account(db, ledger_start=None)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))
    now = utc(EX)
    _store_coverage(db, now=now, dividends=[_dividend_row(listing=None)])
    cash_before = db.query(PaperAccount).one().cash

    result = _settle(db, _load(db, {CODE}, now), now)
    assert "corporate_action_ledger_start_missing" in result.blockers
    assert db.query(PaperCorporateEntitlement).count() == 0
    assert db.query(PaperCorporateActionEvent).count() == 0
    assert db.query(PaperAccount).one().cash == cash_before


# ---------------------------------------------------------------------------
# Final review ledger C1: a receivable survives a fully sold position
# ---------------------------------------------------------------------------


def test_receivable_settles_after_position_is_fully_sold(paper_db):
    """The payment must still arrive when no current position keeps the code."""

    db = paper_db
    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    ex_now = utc(EX)
    _store_coverage(db, now=ex_now, dividends=[_dividend_row(pay=PAY, listing=None)])
    first = _settle(db, _load(db, {CODE}, ex_now), ex_now)
    assert first.blockers == []
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("100.0000")

    # Fully liquidate after the record date and before the pay date: the
    # position row disappears, so cycle membership must come from the
    # outstanding entitlement instead.
    _fill(db, side="sell", quantity=1000, price="10.0000", now=utc(EX, 2, 0))
    db.expire_all()
    assert db.query(PaperPosition).count() == 0

    from app.agent_runtime.paper.contracts import hard_accounting_blockers
    from app.agent_runtime.paper.control import cycle_stock_codes
    from app.agent_runtime.paper.queries import get_paper_summary

    pay_now = utc(PAY)
    _store_coverage(db, now=pay_now, dividends=[_dividend_row(pay=PAY, listing=None)])

    codes = cycle_stock_codes(db)
    assert CODE in codes, "outstanding receivable must stay in the settlement set"
    result = _settle(db, _load(db, codes, pay_now), pay_now)
    assert result.blockers == [], result.blockers

    db.expire_all()
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("0.0000")
    assert entitlement.status == "settled"
    dividend = db.query(PaperCashEvent).filter_by(event_type="dividend").one()
    assert dividend.amount == Decimal("100.0000")

    summary = get_paper_summary(db, now=pay_now)
    account_cash = db.query(PaperAccount).one().cash
    assert summary.receivable == Decimal("0.0000")
    assert summary.total_equity == account_cash
    assert hard_accounting_blockers(corporate_actions.corporate_action_blockers(db)) == []
    assert ledger.audit_paper_ledger(db).ok


# ---------------------------------------------------------------------------
# Scoped re-review item 12: stage-incomplete entitlements keep cycling
# ---------------------------------------------------------------------------


def _direct_term(record: date, ex: date, pay: date) -> CorporateActionTerms:
    return CorporateActionTerms(
        stock_code=CODE,
        business_key="direct-staged-dividend",
        action_type="cash_dividend",
        record_date=record,
        ex_date=ex,
        pay_date=pay,
        listing_date=None,
        cash_per_share=Decimal("0.1000"),
        tax_rate=Decimal("0.0000"),
        implemented=True,
        source_id="fixture:staged",
        vendor="fixture",
    )


def _direct_bundle(record: date, ex: date, pay: date) -> CorporateActionBundle:
    return CorporateActionBundle(
        terms=(_direct_term(record, ex, pay),),
        covered=frozenset({CODE}),
        verified_empty=frozenset(),
    )


def test_entitlement_without_position_reaches_ex_date_and_payment(paper_db):
    """A sale before the ex-date must not strand an already-booked entitlement."""

    db = paper_db
    record = date(2026, 11, 10)
    ex = date(2026, 11, 13)
    pay = date(2026, 11, 20)

    _account(db)
    _fill(db, quantity=1000, price="10.0000", now=utc(BUY_DAY))

    # Record-date close: only the entitlement stage is booked (the ex-date is
    # still in the future), and the projection status already looks "settled".
    record_now = utc(record, 8, 0)  # 16:00 Asia/Shanghai
    result = _settle(db, _direct_bundle(record, ex, pay), record_now)
    assert result.blockers == []
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("0.0000")

    from app.agent_runtime.paper.control import cycle_stock_codes

    # Fully sell before the ex-date: the position row is removed and the
    # receivable/pending projection is still zero, but the ex/pay stages remain.
    _fill(
        db,
        side="sell",
        quantity=1000,
        price="10.0000",
        now=utc(date(2026, 11, 12)),
    )
    db.expire_all()
    assert db.query(PaperPosition).count() == 0
    assert CODE in cycle_stock_codes(db), (
        "an entitlement with open stages must stay in the settlement set"
    )

    ex_now = utc(ex)
    result = _settle(db, _direct_bundle(record, ex, pay), ex_now)
    assert result.blockers == []
    db.expire_all()
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("100.0000")
    assert _events(db, "ex_date_receivable")

    pay_now = utc(pay)
    result = _settle(db, _direct_bundle(record, ex, pay), pay_now)
    assert result.blockers == []
    db.expire_all()
    entitlement = _entitlement(db)
    assert entitlement.receivable_cash == Decimal("0.0000")
    assert entitlement.status == "settled"
    dividend = db.query(PaperCashEvent).filter_by(event_type="dividend").one()
    assert dividend.amount == Decimal("100.0000")
    assert ledger.audit_paper_ledger(db).ok
