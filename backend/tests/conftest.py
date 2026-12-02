import sys
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class PaperClock:
    """A settable aware-UTC clock for deterministic paper-ledger tests."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2026, 11, 17, 1, 30, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("paper clock requires an aware datetime")
        self._now = value
        return self._now


@pytest.fixture()
def router_client() -> Callable[[APIRouter], TestClient]:
    """Build a client for one v1 router with a fresh database and test identity."""
    from app.auth import get_current_api_key
    from app.config import Base, get_db

    def make_client(router: APIRouter) -> TestClient:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,  # Share the in-memory database across request threads.
        )
        Base.metadata.create_all(bind=engine)
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")

        def override_db():
            with session_factory() as db:
                yield db

        async def fake_key():
            return "test-key"

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_api_key] = fake_key
        return TestClient(app)

    return make_client


@pytest.fixture()
def paper_db(tmp_path):
    """Isolated file-backed SQLite session with foreign keys enforced.

    A file (not ``:memory:``) is used so tests can open independent
    connections through ``session.bind`` and verify DB-level constraints.
    """
    from app.config import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'paper_ledger.db'}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture()
def paper_clock():
    return PaperClock()


@pytest.fixture()
def paper_seed():
    """Create verifiable market evidence plus legacy and intraday ledger rows."""

    def seed(db: Session, *, now: datetime | None = None, code: str = "sh.600000"):
        from paper_evidence import seed_paper_evidence

        from app.models.agent_runtime import AgentRun
        from app.models.paper_trading import (
            PaperAccount,
            PaperCashEvent,
            PaperFill,
            PaperOrder,
            PaperPosition,
        )

        at = now or datetime(2026, 11, 17, 1, 30, tzinfo=timezone.utc)
        seed_paper_evidence(db, at, code=code)
        if not db.query(AgentRun).filter_by(run_id="paper-test").first():
            db.add(AgentRun(run_id="paper-test", objective="paper seed"))
            db.flush()
        account = db.query(PaperAccount).filter_by(account_id="default").one()
        account.cash = Decimal("990000.0000")
        account.initial_cash = Decimal("1000000.0000")
        account.execution_mode = "daily_open"
        account.revision = 0
        account.ledger_seq = 0
        account.risk_settings_version = 0

        legacy_order = PaperOrder(
            order_id="seed-legacy",
            run_id="paper-test",
            source="agent",
            execution_mode="daily_open",
            stock_code=code,
            side="buy",
            quantity=100,
            limit_price=Decimal("10.0000"),
            status="filled",
            trade_date=at.date().isoformat(),
            target_trade_date=at.date().isoformat(),
        )
        db.add(legacy_order)
        db.flush()
        db.add(
            PaperFill(
                order_id=legacy_order.order_id,
                fill_seq=1,
                trade_date=at.date().isoformat(),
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
                order_id=legacy_order.order_id,
            )
        )
        account.cash = Decimal("989994.9900")
        account.ledger_seq = 1
        db.add(
            PaperPosition(
                stock_code=code,
                quantity=100,
                pending_quantity=0,
                avg_cost=Decimal("10.0000"),
                total_cost=Decimal("1000.0000"),
            )
        )
        db.add(
            PaperOrder(
                order_id="seed-intraday-open",
                run_id=None,
                source="manual",
                execution_mode="intraday_snapshot",
                order_type="limit",
                stock_code=code,
                side="buy",
                quantity=100,
                limit_price=Decimal("9.9000"),
                status="open",
                trade_date=at.date().isoformat(),
                idempotency_principal="user",
                idempotency_operation="preview",
                idempotency_key="seed-open-1",
                request_fingerprint="seed-fingerprint",
            )
        )
        db.commit()
        return {"account_id": account.account_id, "stock_code": code, "at": at}

    return seed
