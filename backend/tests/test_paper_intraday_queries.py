"""Task 10: complete equity valuation, integrity and stable record queries.

Every test uses the isolated temporary SQLite database from ``paper_db``, a
controlled clock and persisted, verifiable price evidence.  Nothing here
touches a provider or the real ``stock_backtest.db``.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.agent_api.paper import router as paper_router
from app.agent_runtime.paper import queries, service
from app.agent_runtime.paper.contracts import ExecutionFacts, QuoteEvidence
from app.agent_runtime.paper.errors import (
    PaperIntradayModeIncompatible,
    PaperRecordCursorInvalid,
)
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.soak import PaperSoakRunner
from app.auth import get_authenticated_actor, get_current_api_key
from app.config import get_db
from app.domain.paper import PaperRecordFilters
from app.models.market_data import TradingSession
from app.models.models import Stock
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperCorporateActionEvent,
    PaperCorporateEntitlement,
    PaperEquitySnapshot,
    PaperFill,
    PaperOrder,
    PaperOrderReservation,
    PaperPosition,
    PaperQuoteEvidence,
)
from app.services.market_data import naive_utc, store_bars

SHANGHAI = ZoneInfo("Asia/Shanghai")
CODE = "sh.600000"
OTHER = "sh.600001"
FREEZE_CODE = "sh.600009"
TODAY = date(2026, 11, 17)
NOW = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)  # 10:00 Asia/Shanghai


# ---------------------------------------------------------------------------
# fixtures / helpers
# ---------------------------------------------------------------------------


def _account(
    db,
    *,
    cash: str = "1000000.0000",
    initial: str = "1000000.0000",
    mode: str = "intraday_snapshot",
    revision: int = 0,
) -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal(cash),
        initial_cash=Decimal(initial),
        execution_mode=mode,
        paused=False,
        revision=revision,
        ledger_seq=0,
        risk_settings_version=0,
    )
    db.add(row)
    db.commit()
    return row


def _position(
    db,
    code: str = CODE,
    *,
    listed: int = 0,
    pending: int = 0,
    total_cost: str = "0.0000",
) -> PaperPosition:
    row = PaperPosition(
        stock_code=code,
        quantity=listed,
        pending_quantity=pending,
        total_cost=Decimal(total_cost),
        avg_cost=(
            Decimal(total_cost) / (listed + pending)
            if listed + pending
            else Decimal("0.0000")
        ),
    )
    db.add(row)
    db.commit()
    return row


def _quote_evidence(db, code: str, price: str, *, at: datetime = NOW) -> None:
    db.add(
        PaperQuoteEvidence(
            evidence_id=f"quote-{code}-{at.isoformat()}",
            stock_code=code,
            last_price=Decimal(price),
            previous_close=Decimal(price),
            volume_shares=1_000_000,
            market_at=naive_utc(at),
            received_at=naive_utc(at),
            source_id=f"fixture:{code}:{at.isoformat()}",
            vendor="fixture",
            fingerprint=f"fp-{code}-{price}-{at.isoformat()}",
            status="ok",
            stale=False,
        )
    )
    db.commit()


def _session(db, day: date, *, is_open: bool = True, exchange: str = "sh") -> None:
    db.add(
        TradingSession(
            exchange=exchange,
            date=day,
            is_open=is_open,
            provider="fixture",
            observed_at=naive_utc(NOW),
        )
    )
    db.commit()


def _snapshot(
    db,
    *,
    day: date,
    equity: str,
    complete: bool = True,
    kind: str = "daily_close",
) -> PaperEquitySnapshot:
    observed = datetime.combine(day, time(15, 0), tzinfo=SHANGHAI).astimezone(
        timezone.utc
    )
    row = PaperEquitySnapshot(
        account_id="default",
        kind=kind,
        observed_at=naive_utc(observed),
        valuation_at=naive_utc(observed),
        cash=Decimal("1000000.0000"),
        receivable=Decimal("0.0000"),
        market_value=Decimal(equity) - Decimal("1000000.0000"),
        total_equity=Decimal(equity),
        complete=complete,
        valuation_source="fixture",
        source_ids_json={"version": f"fixture-{day.isoformat()}-{equity}"},
    )
    db.add(row)
    db.commit()
    return row


def _bar(db, code: str, day: date, close: str, *, observed_at: datetime) -> None:
    store_bars(
        db,
        code,
        [
            {
                "date": day,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 1_000_000,
                "suspended": False,
                "is_st": False,
            }
        ],
        provider="fixture",
        observed_at=observed_at,
    )
    db.commit()


def _entitlement(
    db,
    *,
    business_key: str = "div-1",
    code: str = CODE,
    receivable: str = "0.0000",
    pending_shares: int = 0,
) -> PaperCorporateEntitlement:
    row = PaperCorporateEntitlement(
        business_key=business_key,
        stock_code=code,
        action_type="cash_dividend",
        record_date=date(2026, 11, 10),
        ex_date=date(2026, 11, 11),
        pay_date=TODAY,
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
    db,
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
        effective_date=TODAY,
        recorded_at=naive_utc(NOW),
        cash_amount=Decimal(cash_amount),
        shares_delta=shares_delta,
        cash_event_id=cash_event_id,
    )
    db.add(row)
    db.commit()
    return row


def _freeze(db, amount: str = "1005.0100") -> None:
    db.add(
        PaperOrder(
            order_id="freeze-order",
            run_id=None,
            source="manual",
            execution_mode="intraday_snapshot",
            order_type="limit",
            stock_code=FREEZE_CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("9.9000"),
            status="open",
        )
    )
    db.flush()
    db.add(
        PaperOrderReservation(
            order_id="freeze-order",
            cash_reserved=Decimal(amount),
            shares_reserved=0,
            status="active",
        )
    )
    db.commit()


def _quote(code: str, price: str, *, at: datetime = NOW) -> QuoteEvidence:
    market = at - timedelta(seconds=3)
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(price),
        previous_close=Decimal(price),
        volume_shares=1_000_000,
        market_at=market,
        received_at=at,
        source_id=f"fixture:{code}:{market.isoformat()}",
        vendor="fixture",
        fingerprint=f"fp-{code}-{price}-{market.isoformat()}",
        status="ok",
        stale=False,
    )


def _facts(db, *, now: datetime = NOW, quotes: dict | None = None) -> ExecutionFacts:
    account = read_account_facts(db, now=now)
    return ExecutionFacts(
        account_revision=account.revision,
        quotes=quotes or {},
        observed_at=now,
    )


@pytest.fixture()
def api(paper_db):
    """A minimal app: real router, authenticated dependencies overridden."""

    factory = sessionmaker(
        bind=paper_db.bind, autoflush=False, expire_on_commit=False
    )
    from app.error_handlers import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(paper_router, prefix="/api/v1")

    def override_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_api_key] = lambda: "test-key"
    app.dependency_overrides[get_authenticated_actor] = lambda: "tester"
    return TestClient(app)


# ---------------------------------------------------------------------------
# Step 1 named tests
# ---------------------------------------------------------------------------


def test_equity_includes_receivable_pending_and_frozen_cash_once(paper_db):
    db = paper_db
    account = _account(db)
    _position(db, CODE, listed=100, pending=50, total_cost="1000.0000")
    _position(db, OTHER, listed=200, pending=0, total_cost="2000.0000")
    _entitlement(db, receivable="100.0000")
    _corporate_event(
        db, "div-1", stage="ex_date_receivable", ledger_seq=1, cash_amount="100.0000"
    )
    account.ledger_seq = 1
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=1))
    _quote_evidence(db, OTHER, "10.0000", at=NOW - timedelta(minutes=1))
    _freeze(db)

    summary = queries.get_paper_summary(db, now=NOW)

    # Equity = cash + receivable + (listed + pending) x price.  A freeze is
    # already inside cash and must not be subtracted from equity a second time.
    assert summary.cash == Decimal("1000000.0000")
    assert summary.reserved_cash == Decimal("1005.0100")
    assert summary.available_cash == Decimal("998994.9900")
    assert summary.receivable == Decimal("100.0000")
    assert summary.market_value == Decimal("3800.0000")
    assert summary.total_equity == Decimal("1003900.0000")
    assert summary.net_pnl == Decimal("3900.0000")
    assert summary.complete is True

    positions = {position.stock_code: position for position in summary.positions}
    assert positions[CODE].listed_quantity == 100
    assert positions[CODE].pending_quantity == 50
    assert positions[CODE].economic_quantity == 150
    assert positions[CODE].market_value == Decimal("1800.0000")
    assert positions[OTHER].market_value == Decimal("2000.0000")
    # Pending shares are part of the economic holding but cannot be sold.
    assert positions[CODE].sellable_quantity == 100


def test_missing_price_retains_last_complete_value(paper_db):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=5))

    first = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW, quotes={CODE: _quote(CODE, "12.0000")}),
        kind="intraday",
        now=NOW,
    )
    db.commit()
    assert first.complete is True
    assert first.total_equity == Decimal("1001200.0000")

    # A new unpriced holding must not be valued at zero and must not hide the
    # last complete observation.
    _position(db, OTHER, listed=10, total_cost="100.0000")

    summary = queries.get_paper_summary(db, now=NOW + timedelta(minutes=1))
    assert summary.complete is False
    assert summary.total_equity is None
    assert summary.market_value is None
    assert summary.net_pnl is None
    assert summary.position_pnl is None
    assert summary.last_complete_equity == Decimal("1001200.0000")
    assert summary.last_complete_at is not None
    assert "missing_price:sh.600001" in (summary.missing_reason or "")

    positions = {position.stock_code: position for position in summary.positions}
    assert positions[OTHER].market_value is None
    assert positions[OTHER].gross_unrealized_pnl is None
    assert "missing_price:sh.600001" in (positions[OTHER].missing_price_reason or "")
    # The priced position keeps its value; only the missing one is withheld.
    assert positions[CODE].market_value == Decimal("1200.0000")


def test_no_previous_complete_close_has_no_daily_return(paper_db):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "11.0000", at=NOW - timedelta(minutes=1))

    summary = queries.get_paper_summary(db, now=NOW)

    assert summary.complete is True
    assert summary.benchmark_available is False
    assert summary.daily_pnl is None
    assert summary.daily_return is None
    assert summary.daily_pnl_reason == "previous_complete_close_missing"


def test_daily_benchmark_requires_previous_trading_day(paper_db):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=1))
    for day, is_open in (
        (date(2026, 11, 13), True),
        (date(2026, 11, 14), False),
        (date(2026, 11, 15), False),
        (date(2026, 11, 16), True),
        (TODAY, True),
    ):
        _session(db, day, is_open=is_open)

    # A Friday close exists, but the verified previous trading day is Monday.
    _snapshot(db, day=date(2026, 11, 13), equity="1000000.0000")
    summary = queries.get_paper_summary(db, now=NOW)
    assert summary.complete is True
    assert summary.benchmark_available is False
    assert summary.daily_pnl is None
    assert summary.daily_return is None
    assert summary.daily_pnl_reason == "previous_complete_close_missing"

    _snapshot(db, day=date(2026, 11, 16), equity="1000500.0000")
    summary = queries.get_paper_summary(db, now=NOW)
    assert summary.benchmark_available is True
    assert summary.benchmark_equity == Decimal("1000500.0000")
    assert summary.benchmark_at.date() == date(2026, 11, 16)
    # Current equity is 1,001,200: 700 versus Monday, not 1,200 versus Friday.
    assert summary.daily_pnl == Decimal("700.0000")
    assert summary.daily_return is not None


def test_accounting_blockers_classify_hard_and_soft(paper_db):
    db = paper_db
    account = _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=1))

    # Unknown/ledger blockers are hard: never publish a complete return.
    account.engine_status_json = {
        "accounting_blockers": ["corporate_action_ledger_start_missing"]
    }
    db.commit()
    summary = queries.get_paper_summary(db, now=NOW)
    assert summary.complete is False
    assert summary.total_equity is None
    assert summary.net_pnl is None
    assert summary.position_pnl is None
    assert summary.daily_pnl is None
    assert summary.daily_return is None
    assert summary.daily_pnl_reason == "valuation_incomplete"
    assert (
        "accounting_blocker:corporate_action_ledger_start_missing"
        in (summary.missing_reason or "")
    )
    assert "corporate_action_ledger_start_missing" in summary.blockers

    # Receivable/pending blockers describe representable assets: soft.
    account.engine_status_json = {
        "accounting_blockers": [
            "corporate_action_receivable_unsettled:div-1",
            "corporate_action_shares_pending:div-2",
        ]
    }
    db.commit()
    db.expire_all()
    summary = queries.get_paper_summary(db, now=NOW)
    assert summary.complete is True
    assert summary.total_equity == Decimal("1001200.0000")
    assert summary.missing_reason is None
    assert summary.daily_pnl_reason == "previous_complete_close_missing"
    assert "corporate_action_receivable_unsettled:div-1" in summary.blockers


def test_equity_observation_requires_verified_session_and_close(
    paper_db, paper_clock
):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=5))
    _session(db, TODAY, is_open=True)
    _session(db, date(2026, 11, 18), is_open=False)  # weekday holiday
    _session(db, date(2026, 11, 21), is_open=False)  # Saturday

    runner = PaperSoakRunner(
        session_factory=sessionmaker(
            bind=db.bind, autoflush=False, expire_on_commit=False
        ),
        clock=paper_clock,
    )

    def observe(at: datetime) -> None:
        paper_clock.set(at)
        runner._record_equity(
            db, _facts(db, now=at, quotes={CODE: _quote(CODE, "12.0000", at=at)})
        )

    def count(kind: str) -> int:
        return db.query(PaperEquitySnapshot).filter_by(kind=kind).count()

    observe(NOW)  # Tuesday 10:00
    assert count("intraday") == 1
    # The same version in the same five-minute bucket is one observation.
    observe(NOW + timedelta(minutes=2))
    assert count("intraday") == 1

    # Lunch break, weekend and a weekday holiday never write intraday points.
    observe(datetime(2026, 11, 17, 4, 0, tzinfo=timezone.utc))  # 12:00
    assert count("intraday") == 1
    observe(datetime(2026, 11, 21, 2, 0, tzinfo=timezone.utc))  # Saturday 10:00
    assert count("intraday") == 1
    observe(datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc))  # holiday 10:00
    assert count("intraday") == 1

    # A non-trading day never writes a close point.
    observe(datetime(2026, 11, 21, 7, 30, tzinfo=timezone.utc))  # Saturday 15:30
    assert count("daily_close") == 0

    # A verified trading day without a same-day daily close stores only an
    # explicitly unverified observation, never a complete benchmark.
    observe(datetime(2026, 11, 17, 7, 30, tzinfo=timezone.utc))  # Tuesday 15:30
    close_rows = db.query(PaperEquitySnapshot).filter_by(kind="daily_close").all()
    assert len(close_rows) == 1
    assert close_rows[0].complete is False
    assert close_rows[0].valuation_source.startswith("unverified_close")

    # Once the verifiable close exists, a later bucket appends a complete point.
    _bar(
        db,
        CODE,
        TODAY,
        "12.0000",
        observed_at=naive_utc(
            datetime(2026, 11, 17, 7, 30, tzinfo=timezone.utc)
        ),
    )
    observe(datetime(2026, 11, 17, 7, 35, tzinfo=timezone.utc))
    close_rows = db.query(PaperEquitySnapshot).filter_by(kind="daily_close").all()
    assert len(close_rows) == 2
    assert any(row.complete for row in close_rows)
    complete = next(row for row in close_rows if row.complete)
    assert complete.total_equity == Decimal("1001200.0000")


def test_daily_open_runner_records_only_verified_close(paper_db, paper_clock, monkeypatch):
    _account(paper_db, mode="daily_open")
    _session(paper_db, TODAY)
    monkeypatch.setattr(
        "app.agent_runtime.paper.control.run_paper_engine_cycle",
        lambda *args, **kwargs: {"mode": "daily_open"},
    )
    runner = PaperSoakRunner(clock=paper_clock)
    runner._run_cycle(paper_db)
    assert paper_db.query(PaperEquitySnapshot).count() == 0

    paper_clock.set(datetime(2026, 11, 17, 7, 10, tzinfo=timezone.utc))
    runner._run_cycle(paper_db)
    close = paper_db.query(PaperEquitySnapshot).one()
    assert close.kind == "daily_close"
    assert close.complete
    assert close.total_equity == Decimal("1000000.0000")


def test_stable_cursor_same_timestamp_no_duplicates(paper_db):
    db = paper_db
    _account(db)
    created = naive_utc(NOW)
    for index in range(5):
        db.add(
            PaperOrder(
                order_id=f"cursor-{index}",
                run_id=None,
                source="manual",
                execution_mode="daily_open",
                order_type="limit",
                stock_code=f"sh.6001{index:02d}",
                side="buy",
                quantity=100,
                limit_price=Decimal("10.0000"),
                status="filled",
                created_at=created,
            )
        )
    db.commit()

    filters = PaperRecordFilters()
    first = queries.list_paper_records(
        db, kind="orders", filters=filters, cursor=None, limit=2
    )
    second = queries.list_paper_records(
        db, kind="orders", filters=filters, cursor=first.next_cursor, limit=2
    )
    third = queries.list_paper_records(
        db, kind="orders", filters=filters, cursor=second.next_cursor, limit=2
    )

    seen = [
        order.order_id for page in (first, second, third) for order in page.orders
    ]
    assert seen == ["cursor-4", "cursor-3", "cursor-2", "cursor-1", "cursor-0"]
    assert len(seen) == len(set(seen)) == 5
    assert first.next_cursor is not None
    assert second.next_cursor is not None
    assert third.next_cursor is None

    # A cursor is bound to the filter that produced it and to its resource.
    with pytest.raises(PaperRecordCursorInvalid):
        queries.list_paper_records(
            db,
            kind="orders",
            filters=PaperRecordFilters(status="filled"),
            cursor=first.next_cursor,
            limit=2,
        )
    with pytest.raises(PaperRecordCursorInvalid):
        queries.list_paper_records(
            db,
            kind="fills",
            filters=PaperRecordFilters(),
            cursor=first.next_cursor,
            limit=2,
        )
    with pytest.raises(PaperRecordCursorInvalid):
        queries.list_paper_records(
            db,
            kind="orders",
            filters=filters,
            cursor="not-a-cursor",
            limit=2,
        )
    with pytest.raises(ValueError):
        queries.list_paper_records(
            db, kind="orders", filters=filters, cursor=None, limit=101
        )


# ---------------------------------------------------------------------------
# Step 4 named tests
# ---------------------------------------------------------------------------


def test_equity_bucket_and_close_revision_are_append_only(paper_db):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=10))

    first = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW, quotes={CODE: _quote(CODE, "12.0000")}),
        kind="intraday",
        now=NOW + timedelta(minutes=1),
    )
    db.commit()
    # Same version inside the same five-minute bucket is not stored twice.
    duplicate = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW, quotes={CODE: _quote(CODE, "12.0000")}),
        kind="intraday",
        now=NOW + timedelta(minutes=3),
    )
    db.commit()
    assert db.query(PaperEquitySnapshot).count() == 1
    assert duplicate.observed_at == first.observed_at

    # A different valuation version is appended as a revision inside the bucket.
    revised = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW, quotes={CODE: _quote(CODE, "12.5000")}),
        kind="intraday",
        now=NOW + timedelta(minutes=4),
    )
    db.commit()
    assert db.query(PaperEquitySnapshot).count() == 2
    assert revised.total_equity == Decimal("1001250.0000")
    bucket_start = datetime.combine(TODAY, time(10, 0), tzinfo=SHANGHAI)
    bucket_end = bucket_start + timedelta(minutes=5)
    for row in db.query(PaperEquitySnapshot).filter_by(kind="intraday"):
        local = row.observed_at.replace(tzinfo=timezone.utc).astimezone(SHANGHAI)
        assert bucket_start <= local < bucket_end

    # A close point uses today's verifiable daily close, never the quote.
    _bar(db, CODE, TODAY, "12.0000", observed_at=naive_utc(NOW + timedelta(minutes=4)))
    close = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW),
        kind="close",
        now=datetime(2026, 11, 17, 7, 0, tzinfo=timezone.utc),  # 15:00 Shanghai
    )
    db.commit()
    assert close.kind == "daily_close"
    assert close.complete is True
    assert "daily_close" in close.valuation_source
    assert close.total_equity == Decimal("1001200.0000")

    # A corrected close appends a new revision and never rewrites evidence.
    _bar(
        db,
        CODE,
        TODAY,
        "12.5000",
        observed_at=naive_utc(datetime(2026, 11, 17, 7, 10, tzinfo=timezone.utc)),
    )
    corrected = queries.record_equity_snapshot(
        db,
        facts=_facts(db, now=NOW),
        kind="close",
        now=datetime(2026, 11, 17, 7, 11, tzinfo=timezone.utc),
    )
    db.commit()
    close_rows = (
        db.query(PaperEquitySnapshot)
        .filter_by(kind="daily_close")
        .order_by(PaperEquitySnapshot.id.asc())
        .all()
    )
    assert len(close_rows) == 2
    assert close_rows[0].total_equity == Decimal("1001200.0000")
    assert close_rows[1].total_equity == Decimal("1001250.0000")
    assert corrected.total_equity == Decimal("1001250.0000")
    # Recording valuations never fabricates a trade.
    assert db.query(PaperFill).count() == 0


def test_cash_payment_does_not_double_count_dividend_income(paper_db):
    db = paper_db
    account = _account(db)
    _entitlement(db, receivable="100.0000")
    _corporate_event(
        db, "div-1", stage="ex_date_receivable", ledger_seq=1, cash_amount="100.0000"
    )
    account.ledger_seq = 1
    db.commit()

    before = queries.get_paper_summary(db, now=NOW)
    assert before.receivable == Decimal("100.0000")
    assert before.total_equity == Decimal("1000100.0000")
    assert before.dividend_income == Decimal("100.0000")

    dividend = PaperCashEvent(
        seq=1,
        event_type="dividend",
        amount=Decimal("100.0000"),
        detail_json={"business_key": "div-1"},
    )
    db.add(dividend)
    db.flush()
    _corporate_event(
        db,
        "div-1",
        stage="cash_settled",
        ledger_seq=2,
        cash_amount="100.0000",
        cash_event_id=dividend.id,
    )
    account = db.query(PaperAccount).one()
    account.cash = Decimal("1000100.0000")
    account.ledger_seq = 2
    db.commit()

    after = queries.get_paper_summary(db, now=NOW + timedelta(minutes=1))
    assert after.cash == Decimal("1000100.0000")
    assert after.receivable == Decimal("0.0000")
    # The dividend arrived once: equity is unchanged and income is not doubled.
    assert after.total_equity == Decimal("1000100.0000")
    assert after.dividend_income == Decimal("100.0000")


def test_old_projection_fails_explicitly_when_incompatible(paper_db):
    db = paper_db
    account = _account(db)
    _position(db, CODE, listed=0, pending=50, total_cost="500.0000")
    _entitlement(db, receivable="100.0000")
    _corporate_event(
        db, "div-1", stage="ex_date_receivable", ledger_seq=1, cash_amount="100.0000"
    )
    account.ledger_seq = 1
    db.commit()

    with pytest.raises(PaperIntradayModeIncompatible) as raised:
        service.account_state(db)
    assert raised.value.error_code == "intraday_mode_incompatible"
    assert "/paper/summary" in str(raised.value.detail)

    with pytest.raises(PaperIntradayModeIncompatible):
        service.attribution_report(db, "2026-11-01", "2026-11-17")

    # The same guard applies to a daily account that nevertheless owns assets
    # the legacy projection cannot represent.
    account.execution_mode = "daily_open"
    db.commit()
    with pytest.raises(PaperIntradayModeIncompatible):
        service.account_state(db)


def test_query_does_not_increment_revision_or_fetch_network(paper_db, monkeypatch):
    db = paper_db
    _account(db, revision=7)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=1))

    from app.agent_runtime.paper import evidence
    from app.services.realtime_service import realtime_service

    def no_network(*_args, **_kwargs):
        raise AssertionError("paper queries must never reach a provider")

    monkeypatch.setattr(realtime_service, "fetch_quotes", no_network)
    monkeypatch.setattr(evidence, "load_execution_facts", no_network)

    before = db.query(PaperAccount).one()
    assert before.revision == 7

    queries.get_paper_summary(db, now=NOW)
    queries.get_paper_positions(db, now=NOW)
    for kind in ("orders", "fills", "cash-events", "corporate-actions", "equity"):
        queries.list_paper_records(
            db,
            kind=kind,
            filters=PaperRecordFilters(),
            cursor=None,
            limit=50,
        )

    db.expire_all()
    account = db.query(PaperAccount).one()
    assert account.revision == 7
    assert db.query(PaperEquitySnapshot).count() == 0
    assert db.query(PaperFill).count() == 0
    assert db.query(PaperCashEvent).count() == 0


# ---------------------------------------------------------------------------
# REST projection contract
# ---------------------------------------------------------------------------


def test_summary_and_record_routes_return_resource_wrappers(paper_db, api):
    db = paper_db
    _account(db)
    _position(db, CODE, listed=100, total_cost="1000.0000")
    _quote_evidence(db, CODE, "12.0000", at=NOW - timedelta(minutes=1))
    _entitlement(db, receivable="0.0000")
    db.add(Stock(code=CODE, name="浦发银行", market="sh"))
    db.commit()

    summary = api.get("/api/v1/paper/summary")
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["execution_mode"] == "intraday_snapshot"
    assert body["paused"] is False
    assert body["settings_version"] == 0
    assert body["matching_model"] == "snapshot-limit-v1"
    assert "未模拟红利差异税" in body["tax_disclosure"]
    assert "engine" in body
    assert body["total_equity"] == "1001200.0000"

    positions = api.get("/api/v1/paper/positions")
    assert positions.status_code == 200, positions.text
    assert positions.json()["positions"][0]["stock_code"] == CODE
    assert positions.json()["positions"][0]["stock_name"] == "浦发银行"
    assert positions.json()["positions"][0]["unrealized_return"] == "0.2000"
    assert positions.json()["positions"][0]["equity_weight"] == "0.0012"

    for path, key in (
        ("/api/v1/paper/fills", "fills"),
        ("/api/v1/paper/cash-events", "cash_events"),
        ("/api/v1/paper/equity", "points"),
        ("/api/v1/paper/corporate-actions", "corporate_actions"),
    ):
        response = api.get(path)
        assert response.status_code == 200, (path, response.text)
        payload = response.json()
        assert key in payload
        assert "next_cursor" in payload

    orders = api.get("/api/v1/paper/orders")
    assert orders.status_code == 200
    assert "orders" in orders.json()

    # New filters switch the orders endpoint to the cursor page but keep the
    # ``orders`` wrapper; invalid limits are rejected.
    paged = api.get("/api/v1/paper/orders", params={"limit": 1})
    assert paged.status_code == 200, paged.text
    assert {"orders", "next_cursor"} <= set(paged.json())
    too_many = api.get("/api/v1/paper/fills", params={"limit": 101})
    assert too_many.status_code == 422
    bad_cursor = api.get("/api/v1/paper/fills", params={"cursor": "bogus"})
    assert bad_cursor.status_code == 422
    assert bad_cursor.json()["error"]["code"] == "invalid_cursor"

    legacy = api.get("/api/v1/paper/account")
    assert legacy.status_code == 409
    assert legacy.json()["error"]["code"] == "intraday_mode_incompatible"
    assert "/paper/summary" in legacy.json()["error"]["message"]


# ---------------------------------------------------------------------------
# Cleanup: query contract for partial points, filters, cursors and fills meta


def test_performance_aligns_index_to_account_window_and_keeps_gaps(paper_db, api, monkeypatch):
    _account(paper_db)
    _snapshot(paper_db, day=date(2026, 11, 10), equity="1200000")
    _snapshot(paper_db, day=date(2026, 11, 11), equity="1400000")
    _snapshot(paper_db, day=date(2026, 11, 12), equity="1000000", complete=False)
    _snapshot(paper_db, day=date(2026, 11, 13), equity="1260000")
    _snapshot(paper_db, day=date(2026, 11, 13), equity="1000000", kind="intraday")
    closes = {9: 100, 10: 200, 11: 205, 12: 210, 13: 220, 16: 300}
    monkeypatch.setattr(
        "app.services.research_data.fetch_index_kline",
        lambda *_: {"payload": {"kline": [
            {"date": f"2026-11-{day:02}", "close": close} for day, close in closes.items()
        ]}},
    )
    params = {"date_from": "2026-11-09", "date_to": "2026-11-16"}
    result = api.get("/api/v1/paper/performance", params=params)
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["start_date"] == "2026-11-10"
    assert body["end_date"] == "2026-11-13"
    assert body["portfolio_return"] == pytest.approx(0.05)
    assert body["benchmark_return"] == pytest.approx(0.10)
    assert body["excess_return"] == pytest.approx(-0.05)
    assert body["max_drawdown"] == pytest.approx(0.10)
    assert body["points"][2]["portfolio_return"] is None

    del closes[13]
    body = api.get("/api/v1/paper/performance", params=params).json()
    assert body["portfolio_return"] == pytest.approx(0.05)
    assert body["benchmark_return"] is None
    assert body["excess_return"] is None
    assert body["beta"] is None


def test_record_stock_filter_applies_before_cursor_pagination(paper_db, api):
    for order_id, code in [("a", CODE), ("b", CODE), ("c", OTHER)]:
        paper_db.add(PaperOrder(order_id=order_id, stock_code=code, side="buy", quantity=100,
                                limit_price=Decimal("10"), source="manual", status="open"))
    paper_db.commit()
    params = {"stock_code": "600000", "limit": 1}
    response = api.get("/api/v1/paper/orders", params=params)
    assert response.status_code == 200, response.text
    page = response.json()
    assert [order["order_id"] for order in page["orders"]] == ["b"]
    assert api.get("/api/v1/paper/orders", params={
        **params, "stock_code": OTHER, "cursor": page["next_cursor"]
    }).status_code == 422
# ---------------------------------------------------------------------------


def test_incomplete_equity_point_never_exposes_a_partial_total(paper_db):
    db = paper_db
    _account(db)
    # A held security without verified price evidence makes the valuation
    # incomplete: cash + receivable is not the account's equity.
    _position(db, CODE, listed=100, total_cost="1000.0000")

    point = queries.record_equity_snapshot(
        db, facts=_facts(db, now=NOW), kind="intraday", now=NOW
    )
    assert point.complete is False
    assert point.total_equity is None
    assert point.market_value is None

    page = queries.list_paper_records(
        db,
        kind="equity",
        filters=PaperRecordFilters(),
        cursor=None,
        limit=50,
    )
    assert page.points[0].total_equity is None

    db.expire_all()
    stored = db.query(PaperEquitySnapshot).one()
    assert stored.complete is False
    assert stored.total_equity is not None  # retained for audit, never returned


def test_equity_and_corporate_action_source_mode_filters_are_rejected(
    paper_db, api
):
    _account(paper_db)
    for path in ("/api/v1/paper/equity", "/api/v1/paper/corporate-actions"):
        for params in ({"source": "manual"}, {"mode": "intraday_snapshot"}):
            response = api.get(path, params=params)
            assert response.status_code == 422, (path, params, response.text)
            assert response.json()["error"]["code"] == "invalid_filter"


def test_malformed_equity_cursor_is_invalid_cursor_not_validation_error(
    paper_db, api
):
    _account(paper_db)
    fingerprint = queries._filter_fingerprint(PaperRecordFilters())
    cursor = queries._encode_cursor("equity", fingerprint, ["not-a-date", 1])
    response = api.get("/api/v1/paper/equity", params={"cursor": cursor})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "invalid_cursor"


def test_fills_page_meta_carries_matching_model_and_tax_disclosure(
    paper_db, api
):
    db = paper_db
    _account(db)
    db.add(
        PaperOrder(
            order_id="fill-order",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            order_type="limit",
            stock_code=CODE,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="filled",
        )
    )
    db.flush()
    db.add(
        PaperFill(
            order_id="fill-order",
            fill_seq=1,
            trade_date=TODAY.isoformat(),
            price=Decimal("10.0000"),
            quantity=100,
            commission=Decimal("5.0000"),
            stamp_tax=Decimal("0.0000"),
            transfer_fee=Decimal("0.0100"),
            ledger_seq=1,
        )
    )
    db.commit()

    response = api.get("/api/v1/paper/fills")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["meta"]["matching_model"] == "snapshot-limit-v1"
    assert "未模拟红利差异税" in body["meta"]["tax_disclosure"]


# ---------------------------------------------------------------------------
# Cleanup: read endpoints never commit the caller's transaction
# ---------------------------------------------------------------------------


def _shared_session_client(db):
    """A real router whose request dependency is the caller's own session."""

    from app.error_handlers import register_error_handlers

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(paper_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_api_key] = lambda: "test-key"
    return TestClient(app)


def test_read_endpoints_do_not_commit_a_callers_pending_write(paper_db):
    db = paper_db
    _account(db, revision=5)
    # An uncommitted write owned by the caller (e.g. a task in one unit of work).
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    client = _shared_session_client(db)
    try:
        assert client.get("/api/v1/paper/summary").status_code == 200
        assert client.get("/api/v1/paper/risk-settings").status_code == 200
        assert client.get("/api/v1/paper/positions").status_code == 200
        assert client.get("/api/v1/paper/engine/health").status_code == 200

        observer = sessionmaker(bind=db.bind)()
        try:
            assert observer.query(PaperPosition).count() == 0
            assert observer.query(PaperAccount).one().revision == 5
        finally:
            observer.close()
    finally:
        db.rollback()


def test_read_endpoint_does_not_persist_an_implicit_account(paper_db):
    db = paper_db
    client = _shared_session_client(db)
    try:
        assert client.get("/api/v1/paper/summary").status_code == 200
        observer = sessionmaker(bind=db.bind)()
        try:
            assert observer.query(PaperAccount).count() == 0
        finally:
            observer.close()
    finally:
        db.rollback()
