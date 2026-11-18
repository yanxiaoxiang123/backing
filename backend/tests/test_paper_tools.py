"""execution.paper.* 工具域测试（规格 v2 决策 21-22；US-3.1/3.2；切片 04）。

覆盖：提议/撤销/查询、参数校验、权限分级、事件 append-only、run/approval 关联。
"""

import pytest
from datetime import datetime, timezone
from paper_evidence import seed_paper_evidence, risk_assessment
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Base
from app.models.agent_runtime import AgentRun, ApprovalRecord
from app.models.models import Stock
from app.models.paper_trading import (
    PaperAccount,
    PaperOrder,
    PaperOrderEvent,
    PaperPosition,
)
from app.tools import DEFAULT_REGISTRY, ToolContext


def _engine():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture()
def db():
    session = sessionmaker(bind=_engine())()
    yield session
    session.close()


def _seed_run_and_stock(db, run_id="run-paper-1"):
    db.add(AgentRun(run_id=run_id, objective="测试"))
    db.add(Stock(code="sh.600519", name="贵州茅台", market="sh"))
    db.add(PaperAccount(account_id="default", cash=1_000_000.0, initial_cash=1_000_000.0))
    db.commit()
    seed_paper_evidence(db, datetime.now(timezone.utc), code="sh.600519")
    return run_id


def _ctx(db, run_id, permissions=("read", "approval")):
    return ToolContext(
        granted_permissions=set(permissions), run_id=run_id, db=db
    )


def _propose(db, run_id, **overrides):
    report = risk_assessment(db, datetime.now(timezone.utc), run_id=run_id, code="sh.600519")
    params = {"stock_code": "sh.600519", "side": "buy", "quantity": 100,
              "risk_artifact_id": report["artifact_id"]}
    params.update(overrides)
    result = DEFAULT_REGISTRY.invoke(
        "execution.paper.propose_order", params, _ctx(db, run_id)
    )
    assert result["ok"] is True
    return result["data"]["order_id"]


class TestPropose:
    def test_creates_order_approval_and_event(self, db):
        run_id = _seed_run_and_stock(db)
        order_id = _propose(db, run_id, limit_price=10.5, trigger_note="测试触发")
        order = (
            db.query(PaperOrder)
            .filter(PaperOrder.order_id == order_id)
            .one()
        )
        assert order.status == "pending_approval"
        assert order.run_id == run_id
        assert order.limit_price == 10.5
        assert order.trigger_note == "测试触发"
        # Omitting execution_mode keeps the legacy daily_open interpretation.
        assert order.execution_mode == "daily_open"
        assert order.source == "agent"
        approval = db.get(ApprovalRecord, order.approval_id)
        assert approval is not None
        assert approval.status == "pending"
        assert approval.action == "paper.order"
        events = (
            db.query(PaperOrderEvent)
            .filter(PaperOrderEvent.order_id == order_id)
            .order_by(PaperOrderEvent.seq.asc())
            .all()
        )
        assert [(e.seq, e.event_type) for e in events] == [(1, "proposed")]

    def test_rejects_unknown_stock(self, db):
        run_id = _seed_run_and_stock(db)
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.propose_order",
            {"stock_code": "sh.999999", "side": "buy", "quantity": 100, "risk_artifact_id": 999},
            _ctx(db, run_id),
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "handler"

    def test_requires_run_context(self, db):
        _seed_run_and_stock(db)
        ctx = ToolContext(granted_permissions={"read", "approval"}, db=db)
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.propose_order",
            {"stock_code": "sh.600519", "side": "buy", "quantity": 100, "risk_artifact_id": 999},
            ctx,
        )
        assert result["ok"] is False
        assert "run" in result["error"]["message"]

    def test_intraday_mode_requires_limit_price_and_idempotency_key(self, db):
        run_id = _seed_run_and_stock(db)
        base = {
            "stock_code": "sh.600519",
            "side": "buy",
            "quantity": 100,
            "risk_artifact_id": 1,
            "execution_mode": "intraday_snapshot",
        }
        missing_price = DEFAULT_REGISTRY.invoke(
            "execution.paper.propose_order",
            {**base, "idempotency_key": "k-1"},
            _ctx(db, run_id),
        )
        assert missing_price["ok"] is False
        missing_key = DEFAULT_REGISTRY.invoke(
            "execution.paper.propose_order",
            {**base, "limit_price": "10.0000"},
            _ctx(db, run_id),
        )
        assert missing_key["ok"] is False

    def test_daily_default_conflicts_with_intraday_account(self, db):
        run_id = _seed_run_and_stock(db)
        db.query(PaperAccount).filter_by(account_id="default").update(
            {"execution_mode": "intraday_snapshot"}
        )
        db.commit()
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.propose_order",
            {"stock_code": "sh.600519", "side": "buy", "quantity": 100, "risk_artifact_id": 1},
            _ctx(db, run_id),
        )
        assert result["ok"] is False
        assert "intraday" in result["error"]["message"]


class TestCancel:
    def test_cancel_pending_order_appends_event(self, db):
        run_id = _seed_run_and_stock(db)
        order_id = _propose(db, run_id)
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order",
            {"order_id": order_id},
            _ctx(db, run_id),
        )
        assert result["ok"] is True
        assert result["data"]["status"] == "cancelled"
        order = (
            db.query(PaperOrder)
            .filter(PaperOrder.order_id == order_id)
            .one()
        )
        assert order.status == "cancelled"
        events = (
            db.query(PaperOrderEvent)
            .filter(PaperOrderEvent.order_id == order_id)
            .order_by(PaperOrderEvent.seq.asc())
            .all()
        )
        assert [(e.seq, e.event_type) for e in events] == [
            (1, "proposed"),
            (2, "cancelled"),
        ]

        # Repeating the tool call is envelope-level idempotent: no new event.
        again = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order",
            {"order_id": order_id},
            _ctx(db, run_id),
        )
        assert again["ok"] is True
        assert again["data"]["status"] == "cancelled"
        events = (
            db.query(PaperOrderEvent)
            .filter(PaperOrderEvent.order_id == order_id)
            .order_by(PaperOrderEvent.seq.asc())
            .all()
        )
        assert [(e.seq, e.event_type) for e in events] == [
            (1, "proposed"),
            (2, "cancelled"),
        ]

    def test_cancel_filled_order_fails(self, db):
        run_id = _seed_run_and_stock(db)
        order_id = _propose(db, run_id)
        order = (
            db.query(PaperOrder)
            .filter(PaperOrder.order_id == order_id)
            .one()
        )
        order.status = "filled"
        db.commit()
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order",
            {"order_id": order_id},
            _ctx(db, run_id),
        )
        assert result["ok"] is False
        assert "order_state:filled" in result["error"]["message"]

    def test_cancel_requires_approval_permission(self, db):
        run_id = _seed_run_and_stock(db)
        order_id = _propose(db, run_id)
        ctx = ToolContext(granted_permissions={"read"}, run_id=run_id, db=db)
        result = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order", {"order_id": order_id}, ctx
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "permission_denied"

    def test_agent_cancel_cannot_modify_other_run_or_manual_order(self, db):
        run_id = _seed_run_and_stock(db)
        db.add(AgentRun(run_id="run-other", objective="other"))
        db.add(
            PaperOrder(
                order_id="po-other-run",
                run_id="run-other",
                source="agent",
                execution_mode="daily_open",
                stock_code="sh.600519",
                side="buy",
                quantity=100,
                status="pending_approval",
            )
        )
        db.add(
            PaperOrder(
                order_id="mo-manual",
                run_id=None,
                source="manual",
                execution_mode="daily_open",
                stock_code="sh.600519",
                side="buy",
                quantity=100,
                status="pending_approval",
            )
        )
        db.add(
            PaperOrder(
                order_id="po-own",
                run_id=run_id,
                source="agent",
                execution_mode="daily_open",
                stock_code="sh.600519",
                side="buy",
                quantity=100,
                status="pending_approval",
            )
        )
        db.commit()
        ctx = _ctx(db, run_id)

        other = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order", {"order_id": "po-other-run"}, ctx
        )
        assert other["ok"] is False
        manual = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order", {"order_id": "mo-manual"}, ctx
        )
        assert manual["ok"] is False
        own = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order", {"order_id": "po-own"}, ctx
        )
        assert own["ok"] is True
        assert own["data"]["status"] == "cancelled"

        no_run = DEFAULT_REGISTRY.invoke(
            "execution.paper.cancel_order",
            {"order_id": "po-own"},
            ToolContext(granted_permissions={"read", "approval"}, db=db),
        )
        assert no_run["ok"] is False


class TestQueries:
    def test_positions_account_orders(self, db):
        run_id = _seed_run_and_stock(db)
        order_id = _propose(db, run_id)
        db.add(
            PaperPosition(stock_code="sh.600519", quantity=100, avg_cost=10.5)
        )
        db.commit()

        ctx = _ctx(db, run_id, permissions=("read",))
        pos_env = DEFAULT_REGISTRY.invoke(
            "execution.paper.positions", {}, ctx
        )
        assert pos_env["ok"] is True
        assert pos_env["data"]["positions"][0]["quantity"] == 100

        acc_env = DEFAULT_REGISTRY.invoke("execution.paper.account", {}, ctx)
        assert acc_env["ok"] is True
        assert acc_env["data"]["cash"] == 1_000_000.0

        ord_env = DEFAULT_REGISTRY.invoke(
            "execution.paper.orders", {"status": "pending_approval"}, ctx
        )
        assert ord_env["ok"] is True
        assert [o["order_id"] for o in ord_env["data"]["orders"]] == [order_id]

    def test_query_tools_are_read_permission(self):
        by_name = {t["name"]: t for t in DEFAULT_REGISTRY.list_tools()}
        for name in (
            "execution.paper.positions",
            "execution.paper.account",
            "execution.paper.orders",
            "execution.paper.risk_settings",
        ):
            assert by_name[name]["permission"] == "read"

    def test_risk_settings_tool_is_read_only(self, db):
        run_id = _seed_run_and_stock(db)
        env = DEFAULT_REGISTRY.invoke(
            "execution.paper.risk_settings", {}, _ctx(db, run_id, permissions=("read",))
        )
        assert env["ok"] is True
        assert env["data"]["version"] == 0
        assert env["data"]["stops"] == {}
        # The agent allowlist exposes exactly these paper tools, including the
        # two approval-gated proposal/cancel tools and no unregistered writes.
        paper_names = {
            name
            for name in DEFAULT_REGISTRY.allowlist
            if name.startswith("execution.paper.")
        }
        assert paper_names == {
            "execution.paper.propose_order",
            "execution.paper.cancel_order",
            "execution.paper.risk_settings",
            "execution.paper.positions",
            "execution.paper.account",
            "execution.paper.orders",
        }
        # Human confirmation/approval and risk-setting writes are never tools.
        assert paper_names.isdisjoint(
            {
                "execution.paper.confirm_order",
                "execution.paper.approve_order",
                "execution.paper.decide_approval",
                "execution.paper.save_risk_settings",
            }
        )
