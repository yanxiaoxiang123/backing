"""execution.paper.* 工具：模拟盘（规格 v2 决策 21-22；US-3.1/3.2）。

- propose_order：提议订单（日线默认 / 显式盘中；盘中必须人工审批）
- cancel_order：只撤销当前 Run 所属的未成交订单
- risk_settings：只读全账户风险设置版本与逐证券止损假设
- positions / account / orders：只读账户状态

权限：下单/撤单 approval；查询 read。人工确认、批准与风险设置保存绝不注册
为 Agent 工具。所有订单关联 run/approval，可全链路追溯。
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.agent_runtime.paper import service as paper_service
from app.agent_runtime.paper.contracts import OrderIntent
from app.agent_runtime.paper.risk_settings import get_risk_settings
from app.domain.stock_codes import normalize_stock_code
from app.models.paper_trading import PaperAccount, PaperOrder, PaperPosition
from app.tools.base import Permission, Tool, ToolContext

PaperSide = Literal["buy", "sell"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProposeOrderParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stock_code: str = Field(
        ..., min_length=1, description="股票代码，支持 sh.600000、sh600000、SH600000 或 600000"
    )
    side: PaperSide
    quantity: int = Field(..., gt=0)
    risk_artifact_id: int = Field(..., gt=0, description="当前运行下已通过的风险评估产物 ID")
    limit_price: Decimal | None = Field(default=None, gt=0)
    trigger_note: str | None = Field(default=None, max_length=500)
    #: Omitted keeps the legacy daily_open interpretation.
    execution_mode: Literal["daily_open", "intraday_snapshot"] = "daily_open"
    #: Intraday proposals need a Run-scoped idempotency key in the tool params.
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _propose_order(params: ProposeOrderParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    stock_code = normalize_stock_code(params.stock_code, db=context.db)

    if params.execution_mode == "daily_open":
        return paper_service.propose_daily_order(
            context.db,
            run_id=context.run_id,
            stock_code=stock_code,
            side=params.side,
            quantity=params.quantity,
            risk_artifact_id=params.risk_artifact_id,
            limit_price=params.limit_price,
            trigger_note=params.trigger_note,
            actor=context.actor,
            vendor=context.vendor,
        )

    if context.run_id is None:
        raise ValueError("缺少 run 上下文（模拟盘订单必须关联 run）")
    if params.limit_price is None:
        raise ValueError("盘中委托必须提供 limit_price")
    if not params.idempotency_key:
        raise ValueError("盘中委托必须提供 idempotency_key")
    intent = OrderIntent(
        stock_code, params.side, params.quantity, params.limit_price
    )
    view = paper_service.propose_agent_order(
        context.db,
        intent,
        run_id=context.run_id,
        risk_artifact_id=params.risk_artifact_id,
        idempotency_key=params.idempotency_key,
        actor=context.actor or "agent_runtime",
        # The service re-reads this clock *after* loading facts so a slow
        # provider cannot make its own evidence look like the future.
        clock=_now,
    )
    order = (
        context.db.query(PaperOrder)
        .filter(PaperOrder.order_id == view.order_id)
        .one_or_none()
    )
    return {
        "source_id": f"paper-order:{view.order_id}",
        "as_of": _now(),
        "vendor": context.vendor,
        "order_id": view.order_id,
        "approval_id": order.approval_id if order is not None else None,
        "status": view.status,
        "stock_code": view.stock_code,
        "side": view.side,
        "quantity": view.quantity,
        "limit_price": (
            format(view.limit_price, "f") if view.limit_price is not None else None
        ),
        "execution_mode": view.execution_mode,
        "risk_artifact_id": params.risk_artifact_id,
        "note": "盘中快照限价单已提交待审批；批准后才授权、冻结并报单",
    }


class CancelOrderParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str = Field(..., min_length=1)


def _cancel_order(params: CancelOrderParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    if context.run_id is None:
        raise ValueError("缺少 run 上下文（Agent 只能撤销当前 Run 的订单）")
    view = paper_service.cancel_order(
        context.db,
        params.order_id,
        actor=context.actor or "agent_runtime",
        run_id=context.run_id,
        now=_now(),
    )
    return {
        "source_id": f"paper-order:{view.order_id}",
        "as_of": _now(),
        "vendor": context.vendor,
        "order_id": view.order_id,
        "status": view.status,
        "note": "订单已撤销",
    }


class NoParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _risk_settings(params: NoParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    snapshot = get_risk_settings(context.db)
    return {
        "source_id": "paper:risk-settings",
        "as_of": _now(),
        "vendor": context.vendor,
        "version": int(snapshot.version),
        "stops": {
            code: format(value, "f")
            for code, value in sorted(snapshot.stops.items())
        },
    }


def _positions(params: NoParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    rows = (
        context.db.query(PaperPosition)
        .order_by(PaperPosition.stock_code.asc())
        .all()
    )
    return {
        "source_id": "paper:positions",
        "as_of": _now(),
        "vendor": context.vendor,
        "positions": [
            {
                "stock_code": row.stock_code,
                "quantity": row.quantity,
                # Legacy tool JSON contract: float at the explicit exit.
                "avg_cost": float(row.avg_cost),
            }
            for row in rows
        ],
    }


def _account(params: NoParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    row = context.db.query(PaperAccount).order_by(PaperAccount.id.asc()).first()
    if row is None:
        raise ValueError("模拟盘账户未初始化")
    return {
        "source_id": "paper:account",
        "as_of": _now(),
        "vendor": context.vendor,
        "account_id": row.account_id,
        "cash": float(row.cash),
        "initial_cash": float(row.initial_cash),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


class OrdersParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str | None = Field(default=None)


def _orders(params: OrdersParams, context: ToolContext) -> dict:
    if context.db is None:
        raise ValueError("缺少数据库会话")
    query = context.db.query(PaperOrder)
    if params.status:
        query = query.filter(PaperOrder.status == params.status)
    rows = query.order_by(PaperOrder.created_at.desc()).limit(100).all()
    return {
        "source_id": "paper:orders",
        "as_of": _now(),
        "vendor": context.vendor,
        "orders": [
            {
                "order_id": row.order_id,
                "run_id": row.run_id,
                "approval_id": row.approval_id,
                "stock_code": row.stock_code,
                "side": row.side,
                "quantity": row.quantity,
                "limit_price": float(row.limit_price) if row.limit_price is not None else None,
                "status": row.status,
                "execution_mode": row.execution_mode,
                "source": row.source,
                "target_trade_date": row.target_trade_date,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
    }


EXECUTION_TOOLS = [
    Tool(
        name="execution.paper.propose_order",
        domain="execution.paper",
        version="1.1.0",
        permission=Permission.APPROVAL,
        description="提议模拟盘订单（日线默认或显式盘中；必须人工审批）",
        input_schema=ProposeOrderParams,
        handler=_propose_order,
    ),
    Tool(
        name="execution.paper.cancel_order",
        domain="execution.paper",
        version="1.1.0",
        permission=Permission.APPROVAL,
        description="撤销当前 Run 所属的未成交模拟盘订单",
        input_schema=CancelOrderParams,
        handler=_cancel_order,
    ),
    Tool(
        name="execution.paper.risk_settings",
        domain="execution.paper",
        version="1.0.0",
        permission=Permission.READ,
        description="查询全账户风险设置版本与逐证券止损假设（只读）",
        input_schema=NoParams,
        handler=_risk_settings,
    ),
    Tool(
        name="execution.paper.positions",
        domain="execution.paper",
        version="1.0.0",
        permission=Permission.READ,
        description="查询模拟盘持仓（只读）",
        input_schema=NoParams,
        handler=_positions,
    ),
    Tool(
        name="execution.paper.account",
        domain="execution.paper",
        version="1.0.0",
        permission=Permission.READ,
        description="查询模拟盘账户现金（只读）",
        input_schema=NoParams,
        handler=_account,
    ),
    Tool(
        name="execution.paper.orders",
        domain="execution.paper",
        version="1.0.0",
        permission=Permission.READ,
        description="查询模拟盘订单列表（只读，可按状态过滤）",
        input_schema=OrdersParams,
        handler=_orders,
    ),
]
