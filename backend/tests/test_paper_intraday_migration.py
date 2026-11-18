"""Precise-money paper ledger schema, compatibility migration and money helpers.

These tests only ever operate on isolated temp SQLite files. They must never
touch ``backend/stock_backtest.db``.
"""

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agent_runtime.paper import service
from app.agent_runtime.paper.contracts import OrderIntent, economic_fingerprint
from app.agent_runtime.paper.ledger import audit_paper_ledger
from app.agent_runtime.paper.money import estimate_fees, money
from app.agent_runtime.paper.rules import Bar, compute_fees
from app.config import settings
from app.domain.paper import IntradayRiskLimits, IntradayRunRiskRequest
from app.models.agent_runtime import AgentRun, ApprovalRecord, ArtifactRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperFill,
    PaperOrder,
    PaperOrderAuthorization,
    PaperOrderReservation,
    PaperPosition,
    PaperQuoteEvidence,
    PaperRiskCheck,
    PaperRiskSettings,
)

BACKEND = Path(__file__).resolve().parents[1]
NEW_TABLES = {
    "paper_risk_settings",
    "paper_corporate_entitlements",
    "paper_corporate_action_events",
    "paper_order_authorizations",
    "paper_order_reservations",
    "paper_risk_checks",
    "paper_quote_evidence",
    "paper_equity_snapshots",
}


def _alembic_config(url: str) -> Config:
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture()
def db_url(tmp_path):
    """Point the real alembic env at an isolated temp SQLite file."""
    url = f"sqlite:///{tmp_path / 'paper_migration.db'}"
    original = settings.DATABASE_URL
    settings.DATABASE_URL = url
    yield url
    settings.DATABASE_URL = original


def _count(engine, table: str) -> int:
    with engine.connect() as conn:
        return conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar()


def _leaves_partial_schema(engine) -> bool:
    tables = set(inspect(engine).get_table_names())
    return bool(NEW_TABLES & tables)


def test_upgrade_preserves_legacy_ledger(db_url):
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "20261031_01")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO agent_runs (run_id, objective, status) VALUES ('run-legacy','history','completed')"
        )
        conn.exec_driver_sql(
            "INSERT INTO approvals (id, run_id, action, summary, status) "
            "VALUES (1,'run-legacy','paper.order','legacy','approved')"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_accounts (account_id, cash, initial_cash) "
            "VALUES ('default', 100000.125, 100000.125)"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_positions (stock_code, quantity, avg_cost) "
            "VALUES ('sh.600000', 100, 10.125)"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_orders "
            "(order_id, run_id, approval_id, stock_code, side, quantity, limit_price, status, target_trade_date) "
            "VALUES ('ord-legacy','run-legacy',1,'sh.600000','buy',100,10.125,'filled','2024-01-02')"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_fills "
            "(order_id, fill_seq, trade_date, price, quantity, commission, stamp_tax, transfer_fee) "
            "VALUES ('ord-legacy',1,'2024-01-02',10.125,100,5,0,0.01015)"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_cash_events (seq, event_type, amount, order_id) "
            "VALUES (1,'buy',-1017.510125,'ord-legacy')"
        )
    before = {
        table: _count(engine, table)
        for table in (
            "paper_accounts",
            "paper_positions",
            "paper_orders",
            "paper_fills",
            "paper_cash_events",
            "approvals",
        )
    }

    command.upgrade(cfg, "head")

    with Session(engine) as db:
        account = db.query(PaperAccount).one()
        position = db.query(PaperPosition).one()
        order = db.query(PaperOrder).one()
        fill = db.query(PaperFill).one()
        cash_event = db.query(PaperCashEvent).one()

        assert isinstance(account.cash, Decimal)
        assert isinstance(account.initial_cash, Decimal)
        assert account.cash == Decimal("100000.1250")
        assert account.initial_cash == Decimal("100000.1250")
        assert isinstance(position.avg_cost, Decimal)
        assert position.avg_cost == Decimal("10.1250")
        assert position.total_cost == Decimal("1012.5000")
        assert position.pending_quantity == 0
        assert isinstance(order.limit_price, Decimal)
        assert order.limit_price == Decimal("10.1250")
        assert order.status == "filled"
        assert order.source == "agent"
        assert order.execution_mode == "daily_open"
        assert order.order_type == "limit"
        assert order.trade_date is None
        assert order.idempotency_key is None
        assert isinstance(fill.price, Decimal)
        assert fill.price == Decimal("10.1250")
        assert fill.commission == Decimal("5.0000")
        assert fill.transfer_fee == Decimal("0.0102")
        assert fill.ledger_seq == 1
        assert isinstance(cash_event.amount, Decimal)
        assert cash_event.amount == Decimal("-1017.5101")
        assert account.revision == 0
        assert account.ledger_seq == 1
        assert account.risk_settings_version == 0
        assert account.execution_mode == "daily_open"
        assert account.paused is False

    after = {
        table: _count(engine, table)
        for table in (
            "paper_accounts",
            "paper_positions",
            "paper_orders",
            "paper_fills",
            "paper_cash_events",
            "approvals",
        )
    }
    assert after == before

    inspector = inspect(engine)
    for table, column in (
        ("paper_accounts", "cash"),
        ("paper_accounts", "initial_cash"),
        ("paper_positions", "avg_cost"),
        ("paper_orders", "limit_price"),
        ("paper_fills", "price"),
        ("paper_fills", "commission"),
        ("paper_fills", "stamp_tax"),
        ("paper_fills", "transfer_fee"),
        ("paper_cash_events", "amount"),
    ):
        column_type = next(
            item["type"] for item in inspector.get_columns(table) if item["name"] == column
        )
        assert isinstance(column_type, sa.Numeric), (table, column, column_type)
        assert (column_type.precision, column_type.scale) == (20, 4)
    # New ledger tables are part of the metadata-driven schema.
    assert NEW_TABLES <= set(inspector.get_table_names())
    engine.dispose()


def test_upgrade_backfills_total_cost_from_fill_replay(db_url):
    """Legacy total cost must use the same allocation as unified replay."""
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "20261031_01")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO agent_runs (run_id, objective, status) "
            "VALUES ('run-cost','history','completed')"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_accounts (account_id, cash, initial_cash) "
            "VALUES ('default', 999934.9415, 1000000)"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_positions (stock_code, quantity, avg_cost) "
            "VALUES ('sh.600000', 50, 1.0001)"
        )
        for order_id, side, quantity, price in (
            ("legacy-buy-1", "buy", 100, 1.0000),
            ("legacy-buy-2", "buy", 100, 1.0001),
            ("legacy-sell", "sell", 150, 1.0002),
        ):
            conn.exec_driver_sql(
                "INSERT INTO paper_orders "
                "(order_id, run_id, stock_code, side, quantity, limit_price, "
                " status, target_trade_date) "
                f"VALUES ('{order_id}', 'run-cost', 'sh.600000', '{side}', "
                f"{quantity}, {price}, 'filled', '2026-11-17')"
            )
        for order_id, price, quantity, commission, stamp, transfer in (
            ("legacy-buy-1", 1.0000, 100, 5, 0, 0.0010),
            ("legacy-buy-2", 1.0001, 100, 5, 0, 0.0010),
            ("legacy-sell", 1.0002, 150, 5, 0.0750, 0.0015),
        ):
            conn.exec_driver_sql(
                "INSERT INTO paper_fills "
                "(order_id, fill_seq, trade_date, price, quantity, commission, "
                " stamp_tax, transfer_fee) "
                f"VALUES ('{order_id}', 1, '2026-11-17', {price}, {quantity}, "
                f"{commission}, {stamp}, {transfer})"
            )
        conn.exec_driver_sql(
            "INSERT INTO paper_cash_events (seq, event_type, amount, order_id) "
            "VALUES (1, 'buy', -105.0010, 'legacy-buy-1'), "
            "(2, 'buy', -105.0110, 'legacy-buy-2'), "
            "(3, 'sell', 144.9535, 'legacy-sell')"
        )

    command.upgrade(cfg, "head")

    with Session(engine) as db:
        position = db.query(PaperPosition).one()
        assert position.quantity == 50
        assert position.avg_cost == Decimal("1.0001")
        # 200.0100 × 150 / 200 = 150.0075 sold; 50.0025 remains. The old
        # avg_cost × quantity backfill would instead produce 50.0050.
        assert position.total_cost == Decimal("50.0025")
        audit = audit_paper_ledger(db)
        assert audit.ok, audit.differences
    engine.dispose()


def test_manual_nullable_run_agent_required(paper_db):
    db = paper_db
    manual = PaperOrder(
        order_id="manual-open",
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        stock_code="sh.600000",
        side="buy",
        quantity=100,
        limit_price=Decimal("10.0000"),
        status="open",
        trade_date="2026-11-17",
    )
    db.add(manual)
    db.commit()
    assert db.query(PaperOrder).filter_by(order_id="manual-open").one().run_id is None

    db.add(
        PaperOrder(
            order_id="agent-without-run",
            run_id=None,
            source="agent",
            execution_mode="daily_open",
            stock_code="sh.600001",
            side="buy",
            quantity=100,
            status="pending_approval",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    db.add(AgentRun(run_id="run-agent", objective="constraint check"))
    db.commit()
    db.add(
        PaperOrder(
            order_id="agent-with-run",
            run_id="run-agent",
            source="agent",
            execution_mode="daily_open",
            stock_code="sh.600001",
            side="buy",
            quantity=100,
            status="pending_approval",
        )
    )
    db.commit()
    assert db.query(PaperOrder).filter_by(order_id="agent-with-run").one().run_id == "run-agent"


def test_only_one_open_intraday_order_per_stock(paper_db):
    db = paper_db
    db.add(
        PaperOrder(
            order_id="open-1",
            run_id=None,
            source="manual",
            execution_mode="intraday_snapshot",
            stock_code="sh.600000",
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="open",
        )
    )
    db.commit()

    db.add(
        PaperOrder(
            order_id="open-2",
            run_id=None,
            source="manual",
            execution_mode="intraday_snapshot",
            stock_code="sh.600000",
            side="sell",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="open",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # The partial index only covers open intraday orders.
    db.add_all(
        [
            PaperOrder(
                order_id="daily-open",
                run_id=None,
                source="manual",
                execution_mode="daily_open",
                stock_code="sh.600000",
                side="buy",
                quantity=100,
                status="open",
            ),
            PaperOrder(
                order_id="other-intraday-open",
                run_id=None,
                source="manual",
                execution_mode="intraday_snapshot",
                stock_code="sh.600001",
                side="buy",
                quantity=100,
                limit_price=Decimal("10.0000"),
                status="open",
            ),
        ]
    )
    db.commit()
    assert db.query(PaperOrder).count() == 3


def test_average_cost_allocates_over_listed_and_pending_shares(paper_db):
    db = paper_db
    account = PaperAccount(
        account_id="default",
        cash=Decimal("1000000.0000"),
        initial_cash=Decimal("1000000.0000"),
    )
    order = PaperOrder(
        order_id="avg-cost-buy",
        run_id=None,
        source="manual",
        stock_code="sh.600000",
        side="buy",
        quantity=100,
        limit_price=Decimal("10.0000"),
        status="approved",
    )
    position = PaperPosition(
        stock_code="sh.600000",
        quantity=0,
        pending_quantity=200,
        avg_cost=Decimal("10.0000"),
        total_cost=Decimal("2000.0000"),
    )
    db.add_all([account, order, position])
    db.commit()

    service._fill_order(
        db,
        account,
        order,
        Bar(date="2026-11-17", open=10.0, high=10.0, low=10.0, close=10.0),
        10.0,
        {},
    )
    db.flush()
    # New total cost 3000 over 100 listed + 200 pending = 10.0000.
    # Dividing only by listed shares would incorrectly produce 30.0000.
    assert position.quantity == 100
    assert position.pending_quantity == 200
    assert position.total_cost == Decimal("3000.0000")
    assert position.avg_cost == Decimal("10.0000")

    sell = PaperOrder(
        order_id="avg-cost-sell",
        run_id=None,
        source="manual",
        stock_code="sh.600000",
        side="sell",
        quantity=50,
        limit_price=Decimal("10.0000"),
        status="approved",
    )
    db.add(sell)
    db.flush()
    service._fill_order(
        db,
        account,
        sell,
        Bar(date="2026-11-17", open=10.0, high=10.0, low=10.0, close=10.0),
        10.0,
        {},
    )
    db.flush()
    # 2500 remaining cost over 50 listed + 200 pending = 10.0000.
    assert position.quantity == 50
    assert position.total_cost == Decimal("2500.0000")
    assert position.avg_cost == Decimal("10.0000")


def test_run_and_evidence_delete_is_restricted(paper_db):
    db = paper_db
    now = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)
    account = PaperAccount(account_id="default", cash=Decimal("1000000.0000"),
                           initial_cash=Decimal("1000000.0000"))
    run = AgentRun(run_id="run-ledger", objective="ledger")
    db.add_all([account, run])
    db.flush()
    approval = ApprovalRecord(run_id=run.run_id, action="paper.order", summary="ledger",
                              status="approved")
    artifact = ArtifactRecord(run_id=run.run_id, artifact_type="portfolio_risk_assessment",
                              uri="risk.json")
    db.add_all([approval, artifact])
    db.flush()
    order = PaperOrder(
        order_id="ord-ledger",
        run_id=run.run_id,
        approval_id=approval.id,
        risk_artifact_id=artifact.id,
        source="agent",
        execution_mode="daily_open",
        stock_code="sh.600000",
        side="buy",
        quantity=100,
        status="filled",
    )
    db.add(order)
    db.flush()
    authorization = PaperOrderAuthorization(
        order_id=order.order_id,
        authenticated_by="user",
        authorized_at=now,
        params_fingerprint="fingerprint",
        source="agent",
        approval_id=approval.id,
        status="consumed",
    )
    reservation = PaperOrderReservation(
        order_id=order.order_id,
        cash_reserved=Decimal("1005.0000"),
        shares_reserved=0,
        status="released",
    )
    quote = PaperQuoteEvidence(
        evidence_id="quote-1",
        stock_code="sh.600000",
        last_price=Decimal("10.0000"),
        previous_close=Decimal("9.9000"),
        volume_shares=100000,
        market_at=now,
        received_at=now,
        source_id="tencent:sh.600000",
        vendor="tencent",
        fingerprint="quote-fingerprint",
        status="ok",
    )
    db.add_all([authorization, reservation, quote])
    db.flush()
    risk_check = PaperRiskCheck(
        check_id="check-1",
        account_id=account.account_id,
        order_id=order.order_id,
        run_id=run.run_id,
        stage="fill",
        allowed=True,
        reason_code="allowed",
        input_json={"order_id": order.order_id},
        input_fingerprint="input-fingerprint",
        account_revision=1,
        rules_version="paper-rules-v1",
        engine_version="paper-engine-v1",
        policy_version="paper-policy-v1",
        settings_version=0,
        checksum="checksum",
    )
    db.add(risk_check)
    db.flush()
    fill = PaperFill(
        order_id=order.order_id,
        fill_seq=1,
        trade_date="2026-11-17",
        price=Decimal("10.0000"),
        quantity=100,
        commission=Decimal("5.0000"),
        stamp_tax=Decimal("0.0000"),
        transfer_fee=Decimal("0.0100"),
        ledger_seq=1,
        authorization_id=authorization.id,
        risk_check_id=risk_check.id,
        quote_evidence_id=quote.id,
    )
    db.add(fill)
    db.commit()

    def _blocked(statement):
        with pytest.raises(IntegrityError):
            db.execute(statement)
            db.commit()
        db.rollback()

    _blocked(sa.delete(AgentRun).where(AgentRun.run_id == "run-ledger"))
    _blocked(sa.delete(ApprovalRecord).where(ApprovalRecord.id == approval.id))
    _blocked(sa.delete(ArtifactRecord).where(ArtifactRecord.id == artifact.id))
    _blocked(sa.delete(PaperQuoteEvidence).where(PaperQuoteEvidence.id == quote.id))
    _blocked(sa.delete(PaperRiskCheck).where(PaperRiskCheck.id == risk_check.id))
    _blocked(sa.delete(PaperOrder).where(PaperOrder.order_id == order.order_id))

    assert db.query(PaperOrder).count() == 1
    assert db.query(PaperFill).count() == 1
    assert db.query(PaperRiskCheck).count() == 1
    assert db.query(PaperQuoteEvidence).count() == 1


def test_money_rounds_half_up():
    assert money("0.00005") == Decimal("0.0001")
    assert money("0.000049") == Decimal("0.0000")
    assert money(Decimal("-0.00005")) == Decimal("-0.0001")
    assert money(3) == Decimal("3.0000")
    assert money("10.12345") == Decimal("10.1235")

    for rejected in (0.1, float("nan"), float("inf"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises((TypeError, ValueError)):
            money(rejected)
    for rejected_text in ("NaN", "Infinity", "-Infinity", "abc"):
        with pytest.raises(ValueError):
            money(rejected_text)


def test_domain_money_validators_return_validation_errors():
    # A float must be rejected as a request validation error (422), not leak a
    # raw TypeError that FastAPI would turn into a 500.
    with pytest.raises(ValidationError) as limits_error:
        IntradayRiskLimits(max_single_weight=0.15)
    assert "binary floats" in str(limits_error.value)

    with pytest.raises(ValidationError) as request_error:
        IntradayRunRiskRequest(
            targets=[{"stock_code": "sh.600000", "target_weight": 0.1, "reason": "x"}],
            limit_prices={"sh.600000": "10.0000"},
            risk_settings_version=0,
        )
    assert "binary floats" in str(request_error.value)


def test_estimate_fees_are_decimal_and_keep_legacy_float_entry():
    buy = estimate_fees("buy", Decimal("10.0000"), 1000)
    assert isinstance(buy.commission, Decimal)
    assert buy.commission == Decimal("5.0000")
    assert buy.stamp_tax == Decimal("0.0000")
    assert buy.transfer_fee == Decimal("0.1000")
    assert buy.total == Decimal("5.1000")
    assert buy.fee_version == "paper-fees-v1"

    sell = estimate_fees("sell", Decimal("10.0000"), 1000)
    assert sell.stamp_tax == Decimal("5.0000")
    assert sell.total == Decimal("10.1000")

    # The legacy daily entry normalises the float at the compatibility boundary.
    legacy = compute_fees("sell", 10_000.0)
    assert isinstance(legacy.commission, float)
    assert legacy.commission == pytest.approx(5.0)
    assert legacy.stamp_tax == pytest.approx(5.0)
    assert legacy.transfer_fee == pytest.approx(0.1, abs=1e-6)
    assert legacy.total == pytest.approx(10.1, abs=1e-6)

    with pytest.raises(ValueError):
        estimate_fees("hold", Decimal("10.0000"), 100)
    with pytest.raises(ValueError):
        estimate_fees("buy", Decimal("10.0000"), 0)


def test_economic_fingerprint_is_stable_and_economic_only():
    first = OrderIntent("sh.600000", "buy", 100, Decimal("10.5"))
    same = OrderIntent("sh.600000", "buy", 100, Decimal("10.5000"))
    assert economic_fingerprint(first) == economic_fingerprint(same)
    assert economic_fingerprint(first) != economic_fingerprint(
        OrderIntent("sh.600000", "buy", 200, Decimal("10.5"))
    )
    assert economic_fingerprint(first) != economic_fingerprint(
        OrderIntent("sh.600000", "sell", 100, Decimal("10.5"))
    )
    assert economic_fingerprint(first) != economic_fingerprint(
        OrderIntent("sh.600001", "buy", 100, Decimal("10.5"))
    )


def test_upgrade_failure_rolls_back_without_partial_tables(db_url):
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "20261031_01")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        # Name collision with the new open-order partial unique index. The
        # index is created after new tables and old-table alterations, so a
        # successful cleanup must remove every half-created object.
        conn.exec_driver_sql(
            "CREATE INDEX uq_paper_orders_open_intraday_stock ON paper_orders (id)"
        )

    with pytest.raises(Exception):
        command.upgrade(cfg, "head")

    assert not _leaves_partial_schema(engine)
    order_columns = {c["name"] for c in inspect(engine).get_columns("paper_orders")}
    assert "source" not in order_columns
    assert "execution_mode" not in order_columns
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "20261031_01"

    # The failed attempt leaves a usable database: removing the artificial
    # collision lets the same upgrade complete.
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX uq_paper_orders_open_intraday_stock")
    command.upgrade(cfg, "head")
    assert NEW_TABLES <= set(inspect(engine).get_table_names())
    engine.dispose()


def test_downgrade_refuses_to_delete_new_ledger_data(db_url):
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO paper_accounts (account_id, cash, initial_cash) "
            "VALUES ('default', '1000000.0000', '1000000.0000')"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_risk_checks "
            "(check_id, account_id, stage, allowed, input_json, input_fingerprint, "
            " account_revision, rules_version, engine_version, policy_version, settings_version, checksum) "
            "VALUES ('check-1','default','preview',1,'{}','fp',0,'rules','engine','policy',0,'sum')"
        )

    with pytest.raises(RuntimeError, match="downgrade"):
        command.downgrade(cfg, "20261031_01")

    assert "paper_risk_checks" in inspect(engine).get_table_names()
    assert _count(engine, "paper_risk_checks") == 1
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar() == "20261117_01"

    with engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM paper_risk_checks")
    command.downgrade(cfg, "20261031_01")
    assert not _leaves_partial_schema(engine)
    assert _count(engine, "paper_accounts") == 1
    engine.dispose()


def test_downgrade_refuses_intraday_account_mode_or_ledger_start(db_url):
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO paper_accounts "
            "(account_id, cash, initial_cash, execution_mode, ledger_start_at) "
            "VALUES ('default', '1000000.0000', '1000000.0000', "
            "'intraday_snapshot', '2026-11-17 00:00:00')"
        )

    with pytest.raises(RuntimeError, match="downgrade"):
        command.downgrade(cfg, "20261031_01")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE paper_accounts SET execution_mode = 'daily_open' WHERE account_id = 'default'"
        )
    with pytest.raises(RuntimeError, match="downgrade"):
        command.downgrade(cfg, "20261031_01")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE paper_accounts SET ledger_start_at = NULL, engine_status_json = '{}' "
            "WHERE account_id = 'default'"
        )
    with pytest.raises(RuntimeError, match="downgrade"):
        command.downgrade(cfg, "20261031_01")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE paper_accounts SET engine_status_json = NULL WHERE account_id = 'default'"
        )
    command.downgrade(cfg, "20261031_01")
    assert "paper_risk_checks" not in inspect(engine).get_table_names()
    assert _count(engine, "paper_accounts") == 1
    engine.dispose()


def test_account_scope_risk_settings_are_unique_per_version(paper_db):
    db = paper_db
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("1000000.0000"),
            initial_cash=Decimal("1000000.0000"),
        )
    )
    db.commit()
    now = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)
    first = PaperRiskSettings(
        account_id="default",
        scope="account",
        stock_code=None,
        version=3,
        stop_loss_pct=Decimal("0.0500"),
        authenticated_by="user",
        effective_at=now,
    )
    db.add(first)
    db.commit()

    db.add(
        PaperRiskSettings(
            account_id="default",
            scope="account",
            stock_code=None,
            version=3,
            stop_loss_pct=Decimal("0.0600"),
            authenticated_by="user",
            effective_at=now,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    assert db.query(PaperRiskSettings).count() == 1

    # Security-scope rows keep using the four-column uniqueness.
    db.add(
        PaperRiskSettings(
            account_id="default",
            scope="security",
            stock_code="sh.600000",
            version=3,
            stop_loss_pct=Decimal("0.0500"),
            authenticated_by="user",
            effective_at=now,
        )
    )
    db.commit()
    assert db.query(PaperRiskSettings).count() == 2


def test_seed_fixtures_create_verifiable_ledger(paper_db, paper_clock, paper_seed):
    seeded = paper_seed(paper_db, now=paper_clock())
    assert paper_clock() == datetime(2026, 11, 17, 1, 30, tzinfo=timezone.utc)
    account = paper_db.query(PaperAccount).one()
    assert account.execution_mode == "daily_open"
    assert account.cash == Decimal("989994.9900")
    legacy = paper_db.query(PaperOrder).filter_by(order_id="seed-legacy").one()
    assert legacy.source == "agent"
    assert legacy.execution_mode == "daily_open"
    intraday = paper_db.query(PaperOrder).filter_by(order_id="seed-intraday-open").one()
    assert intraday.source == "manual" and intraday.run_id is None
    assert intraday.status == "open"
    assert paper_db.query(PaperFill).filter_by(order_id="seed-legacy").one().ledger_seq == 1
    assert seeded["stock_code"] == "sh.600000"


def test_fresh_upgrade_from_earlier_revision_reaches_head(db_url):
    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "20260316_01")
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    inspector = inspect(engine)
    assert NEW_TABLES <= set(inspector.get_table_names())
    order_columns = {c["name"] for c in inspector.get_columns("paper_orders")}
    assert {"source", "execution_mode", "order_type", "idempotency_key"} <= order_columns
    engine.dispose()


# ---------------------------------------------------------------------------
# Final review ledger I2: the 22-character authorization event must fit
# ---------------------------------------------------------------------------


def test_order_event_type_column_accepts_authorization_consumed(db_url):
    """MySQL strict mode needs VARCHAR(32); SQLite must reflect the same width."""

    from app.models.paper_trading import PaperOrderEvent as OrderEventModel

    cfg = _alembic_config(db_url)
    command.upgrade(cfg, "head")
    engine = create_engine(db_url)
    columns = {
        column["name"]: column
        for column in inspect(engine).get_columns("paper_order_events")
    }
    assert getattr(columns["event_type"]["type"], "length", None) == 32
    assert OrderEventModel.__table__.c.event_type.type.length == 32

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO paper_orders "
            "(order_id, stock_code, side, quantity, status, source, execution_mode, order_type) "
            "VALUES ('ord-auth-consume','sh.600000','buy',100,'open','manual',"
            "'intraday_snapshot','limit')"
        )
        conn.exec_driver_sql(
            "INSERT INTO paper_order_events (order_id, seq, event_type, detail_json) "
            "VALUES ('ord-auth-consume', 1, 'authorization_consumed', '{}')"
        )
    assert _count(engine, "paper_order_events") == 1
