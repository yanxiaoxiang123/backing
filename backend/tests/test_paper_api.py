"""模拟盘 API 测试（规格 v2 决策 21；US-3.1/3.2；切片 05）。

覆盖：审批决策端点、手动撮合、账户/订单/事件查询、认证（401）以及旧
account/orders 包装的数值类型兼容。所有用例与请求共用同一个文件数据库。
"""

from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.middleware.sessions import SessionMiddleware

from app.agent_api.paper import router
from app.auth import get_current_api_key
from app.config import get_db
from app.error_handlers import register_error_handlers
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.models import Stock
from app.models.paper_trading import (
    PaperAccount,
    PaperOrder,
    PaperOrderEvent,
    PaperPosition,
)


@pytest.fixture()
def client(paper_db):
    session_factory = sessionmaker(
        bind=paper_db.bind, autoflush=False, expire_on_commit=False
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(router, prefix="/api/v1")

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    async def fake_key():
        return "test-key"

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_api_key] = fake_key
    return TestClient(app)


@pytest.fixture()
def no_auth_client(paper_db):
    session_factory = sessionmaker(
        bind=paper_db.bind, autoflush=False, expire_on_commit=False
    )
    app = FastAPI()
    register_error_handlers(app)
    app.add_middleware(SessionMiddleware, secret_key="task8-no-auth-secret")
    app.include_router(router, prefix="/api/v1")

    def override_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    return TestClient(app)


def _seed_pending(db):
    db.add(AgentRun(run_id="run-1", objective="测试"))
    db.add(Stock(code="sh.600000", name="浦发银行", market="sh"))
    order = PaperOrder(
        order_id="po-1",
        run_id="run-1",
        stock_code="sh.600000",
        side="buy",
        quantity=100,
        status="pending_approval",
    )
    db.add(order)
    db.flush()
    approval = ApprovalRecord(
        run_id="run-1", action="paper.order", summary="buy 100 股", status="pending"
    )
    db.add(approval)
    db.flush()
    order.approval_id = approval.id
    db.add(PaperOrderEvent(order_id=order.order_id, seq=1, event_type="proposed"))
    db.commit()
    return approval.id


def test_decide_approval_endpoint(paper_db, client):
    approval_id = _seed_pending(paper_db)
    resp = client.post(
        f"/api/v1/agent-runs/run-1/approvals/{approval_id}/decide",
        json={"decision": "bogus"},
    )
    assert resp.status_code == 422


def test_decide_unknown_approval(client):
    resp = client.post(
        "/api/v1/agent-runs/run-1/approvals/99999/decide",
        json={"decision": "approved"},
    )
    assert resp.status_code == 400


def test_unknown_run_lists_no_approvals(client):
    resp = client.get("/api/v1/agent-runs/no-order-run/approvals")
    assert resp.status_code == 200
    assert resp.json() == {"approvals": []}


def test_approval_list_adds_order_fields_without_changing_legacy_shape(paper_db, client):
    db = paper_db
    db.add(AgentRun(run_id="run-card", objective="审批卡"))
    approval = ApprovalRecord(
        run_id="run-card", action="paper.order", summary="buy 100 股", status="pending"
    )
    db.add(approval)
    db.flush()
    db.commit()

    resp = client.get("/api/v1/agent-runs/run-card/approvals")
    assert resp.status_code == 200
    card = resp.json()["approvals"][0]
    for legacy in (
        "id",
        "run_id",
        "action",
        "summary",
        "direction",
        "target_position_pct",
        "risk_summary",
        "expires_at",
        "status",
        "decided_by",
        "decided_at",
        "created_at",
    ):
        assert legacy in card
    assert card["order_id"] is None
    assert card["execution_mode"] is None
    assert card["source"] is None
    assert card["risk_settings_version"] is None
    assert card["valid_until"] is None
    assert card["order_status"] is None


def test_match_cycle_endpoint(client):
    resp = client.post("/api/v1/paper/match")
    assert resp.status_code == 200
    assert resp.json()["processed"] == 0


def test_account_and_orders_endpoints(client):
    account = client.get("/api/v1/paper/account")
    assert account.status_code == 200
    assert account.json()["account_id"] == "default"

    orders = client.get("/api/v1/paper/orders")
    assert orders.status_code == 200
    assert isinstance(orders.json()["orders"], list)

    events = client.get("/api/v1/paper/events")
    assert events.status_code == 200
    assert "order_events" in events.json()
    assert "cash_events" in events.json()


def test_old_account_and_order_wrappers_keep_numeric_shapes(paper_db, client):
    paper_db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("1000.5000"),
            initial_cash=Decimal("2000.0000"),
        )
    )
    paper_db.add(
        PaperPosition(
            stock_code="sh.600000",
            quantity=100,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    paper_db.add(
        PaperOrder(
            order_id="po-legacy",
            run_id=None,
            source="manual",
            execution_mode="daily_open",
            stock_code="sh.600000",
            side="buy",
            quantity=100,
            limit_price=Decimal("10.5000"),
            status="filled",
            target_trade_date="2026-11-17",
        )
    )
    paper_db.commit()

    account = client.get("/api/v1/paper/account").json()
    assert account["cash"] == 1000.5
    assert isinstance(account["cash"], float)
    assert isinstance(account["positions"][0]["avg_cost"], float)

    orders = client.get("/api/v1/paper/orders").json()["orders"]
    assert orders[0]["limit_price"] == 10.5
    assert isinstance(orders[0]["limit_price"], float)
    assert isinstance(orders[0]["created_at"], str)


def test_attribution_forwards_run_id(client, monkeypatch):
    captured = {}

    def fake_report(_db, start, end, *, benchmark_series, run_id):
        captured.update(start=start, end=end, run_id=run_id)
        return {"run_id": run_id, "benchmark_available": bool(benchmark_series)}

    monkeypatch.setattr(
        "app.services.research_data.fetch_index_kline",
        lambda *_args: {"payload": {"kline": [{"close": 100}, {"close": 101}]}},
    )
    monkeypatch.setattr(
        "app.agent_api.paper.paper_service.attribution_report", fake_report
    )

    response = client.get(
        "/api/v1/paper/attribution",
        params={
            "run_id": "run-target",
            "start_date": "2026-08-01",
            "end_date": "2026-08-05",
        },
    )

    assert response.status_code == 200
    assert response.json()["run_id"] == "run-target"
    assert captured == {
        "start": "2026-08-01",
        "end": "2026-08-05",
        "run_id": "run-target",
    }


def test_no_auth_rejected(no_auth_client):
    resp = no_auth_client.get("/api/v1/paper/account")
    assert resp.status_code == 401
