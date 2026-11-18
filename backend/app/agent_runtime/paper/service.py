"""模拟盘编排服务（规格 v2 决策 21-23；US-3.1/3.2/3.5）。

- decide_approval：审批状态机（approve/reject/expired），联动订单与事件
- run_matching_cycle：每日撮合循环（确定性、可重入、单事务原子）
- ensure_account：默认账户初始化

撮合规则见 ``rules.py``；本服务负责把纯函数规则应用到 DB 状态，
并保证「无审批不成交」「一次性窗口」「T+1」「现金/可用校验」。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import ExecutionFacts, OrderIntent
from app.agent_runtime.paper.errors import (
    PaperLedgerBusy,
    PaperModeConflict,
    PaperPaused,
)
from app.agent_runtime.paper.ledger import cost_for_sale
from app.agent_runtime.paper.money import estimate_fees, legacy_money, money
from app.agent_runtime.paper.rules import (
    Bar,
    available_to_sell,
    match_order,
    price_limit_pct,
    validate_order,
)
from app.agent_runtime.paper.locking import PaperLockBusy, paper_mutation_lock
from app.services.market_data import load_bars, next_session, session_statuses
from app.services.paper_order_risk import validate_order_risk
from app.models.agent_runtime import ApprovalRecord
from app.models.paper_trading import (
    PaperAccount,
    PaperCashEvent,
    PaperFill,
    PaperOrder,
    PaperOrderEvent,
    PaperPosition,
)

logger = logging.getLogger(__name__)

#: 进程级撮合互斥：soak 线程与手动 match API 不得并发处理同一订单
#: （否则 cash/order 事件 seq 分配竞态；规格风险 4：SQLite 并发写）。

DEFAULT_ACCOUNT_ID = "default"
DEFAULT_INITIAL_CASH = Decimal("1000000.0000")
CHINA_TZ = ZoneInfo("Asia/Shanghai")


def _now_utc() -> datetime:
    """可替换时钟：生产使用 UTC，测试可注入确定时间。"""
    return datetime.now(timezone.utc)


def _judgement_before(now: datetime | None, clock: Any | None) -> datetime:
    """Time used to start an entrypoint (before any provider request)."""

    if now is not None:
        return now
    if clock is not None:
        return clock()
    return _now_utc()


def _judgement_after(now: datetime | None, clock: Any | None) -> datetime:
    """Judgement time read *after* facts loading returns.

    A slow provider advances an injected ``clock``; the pre-fetch ``now`` would
    then look earlier than ``facts.observed_at`` and every entrypoint would
    reject its own evidence as "from the future".  Deterministic callers that
    already injected facts and an explicit ``now`` keep that instant.
    """

    if clock is not None:
        return clock()
    if now is not None:
        return now
    return _now_utc()


@contextmanager
def _mutating(db: Session):
    """Acquire the account lock and map contention to the stable busy error."""

    try:
        with paper_mutation_lock(db):
            yield
    except PaperLockBusy as exc:
        raise PaperLedgerBusy() from exc


def ensure_account(db: Session, *, commit: bool = True) -> PaperAccount:
    """默认模拟盘账户（物化投影；现金可由事件重放重建）。

    Read-only callers pass ``commit=False``: they may flush the row so their own
    queries see it, but they must never commit an outer unit of work (or the
    caller's pending writes) implicitly.  Write entrypoints keep the historical
    commit behaviour and own their transaction.
    """

    row = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if row is None:
        row = PaperAccount(
            account_id=DEFAULT_ACCOUNT_ID,
            cash=DEFAULT_INITIAL_CASH,
            initial_cash=DEFAULT_INITIAL_CASH,
            execution_mode="daily_open",
            paused=False,
            revision=0,
            ledger_seq=0,
            risk_settings_version=0,
        )
        db.add(row)
        if commit:
            db.commit()
            db.refresh(row)
        else:
            db.flush()
    return row


def _next_order_event_seq(db: Session, order_id: str) -> int:
    # autoflush=False 的会话：先 flush 挂起事件，max() 才能看到（seq 分配正确）
    db.flush()
    return (
        db.query(func.max(PaperOrderEvent.seq))
        .filter(PaperOrderEvent.order_id == order_id)
        .scalar()
        or 0
    ) + 1


def _next_cash_event_seq(db: Session) -> int:
    db.flush()
    return (db.query(func.max(PaperCashEvent.seq)).scalar() or 0) + 1


def _next_trading_day(db: Session, stock_code: str, after: date) -> str | None:
    """Use an explicit verified calendar, independently of price arrival."""
    try:
        return next_session(db, stock_code.split(".")[0], after).isoformat()
    except ValueError:
        return None


def _find_bar(db: Session, stock_code: str, trade_date: str) -> tuple[Bar | None, float | None]:
    """返回 (target 日 bar, prev_close)；无 bar 或无可比前收盘返回 (None, None)。"""
    target = date.fromisoformat(trade_date)
    from datetime import timedelta

    frame, _ = load_bars(db, stock_code, target - timedelta(days=45), target, observed_before=_now_utc())
    if frame.empty:
        return None, None
    row = frame.iloc[-1]
    if row["date"] != target:
        return None, float(row["close"])
    previous = float(frame.iloc[-2]["close"]) if len(frame) > 1 else None
    return Bar(date=trade_date, **{key: float(row[key]) for key in ("open", "high", "low", "close")},
               volume=float(row["volume"]), suspended=bool(row["suspended"]), is_st=row["is_st"]), previous


def _bought_today(db: Session, stock_code: str, trade_date: str) -> int:
    """当日（T）买入份额：T+1 规则下当日不可卖。"""
    return (
        db.query(func.coalesce(func.sum(PaperFill.quantity), 0))
        .filter(
            PaperFill.trade_date == trade_date,
        )
        .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
        .filter(PaperOrder.stock_code == stock_code, PaperOrder.side == "buy")
        .scalar()
        or 0
    )


def decide_approval(
    db: Session,
    approval_id: int,
    decision: str,
    *,
    decided_by: str = "user",
    facts: Any | None = None,
    now: datetime | None = None,
    clock: Any | None = None,
) -> dict[str, Any]:
    """Legacy approval entry; dispatch by the order's fixed execution mode.

    Daily orders keep the original ``approved``/next-session semantics.  An
    intraday order is routed to :mod:`paper.orders` where the artifact, facts
    and risk are re-validated under the account lock.  Callers may inject
    execution facts (REST/tests); otherwise every retained position and active
    order is loaded before the lock is taken, because the provider request must
    not run inside the ledger lock.  The judgement time is read after loading.
    """
    order = (
        db.query(PaperOrder)
        .filter(PaperOrder.approval_id == approval_id)
        .one_or_none()
    )
    if order is not None and order.execution_mode == "intraday_snapshot":
        from app.agent_runtime.paper.orders import decide_intraday_approval

        at = _judgement_before(now, clock)
        loaded_facts = facts or execution_facts(
            db, {order.stock_code}, now=at, clock=clock
        )
        judgement = _judgement_after(now, clock)
        view = decide_intraday_approval(
            db,
            approval_id,
            decision,
            actor=decided_by,
            facts=loaded_facts,
            now=judgement,
        )
        approval = db.get(ApprovalRecord, approval_id)
        return {
            "approval_id": approval_id,
            "status": approval.status if approval is not None else view.status,
            "order_id": view.order_id,
            "target_trade_date": None,
            "decided_by": decided_by,
            "decided_at": (approval.decided_at.isoformat() if approval and approval.decided_at else None),
        }
    with _mutating(db):
        return _decide_approval_locked(
            db, approval_id, decision, decided_by=decided_by
        )


def _decide_approval_locked(db: Session, approval_id: int, decision: str, *, decided_by: str) -> dict[str, Any]:
    """审批状态机：pending → approved/rejected（联动 paper 订单）。

    - approved：订单进入 approved，target_trade_date = 审批后下一交易日
      （一次性窗口；窗口过后未成交则 expired）
    - rejected：订单 rejected
    """
    if decision not in ("approved", "rejected"):
        raise ValueError(f"非法决策: {decision}")
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is not None and bool(account.paused):
        raise PaperPaused()
    approval = db.get(ApprovalRecord, approval_id)
    if approval is None:
        raise ValueError(f"审批不存在: {approval_id}")
    if approval.status != "pending":
        raise ValueError(f"审批状态 {approval.status} 不可再决策")

    decided_at = _now_utc()
    trade_day = decided_at.astimezone(CHINA_TZ).date()
    order = (
        db.query(PaperOrder)
        .filter(PaperOrder.approval_id == approval.id)
        .one_or_none()
    )
    proof, target = None, None
    if order is not None and decision == "approved":
        proof = validate_order_risk(db, run_id=order.run_id, risk_artifact_id=order.risk_artifact_id,
                                     stock_code=order.stock_code, side=order.side, quantity=order.quantity,
                                     at=decided_at, stage="approve",
                                     limit_price=float(order.limit_price) if order.limit_price is not None else None,
                                     order_id=order.order_id)
        target = _next_trading_day(db, order.stock_code, trade_day)
        if target is None:
            raise ValueError("缺少审批后下一交易日的已验证日历，不能批准订单")
    approval.status = decision
    approval.decided_by = decided_by
    approval.decided_at = decided_at
    if order is not None:
        if decision == "approved":
            order.status = "approved"
            order.target_trade_date = target
            db.add(
                PaperOrderEvent(
                    order_id=order.order_id,
                    seq=_next_order_event_seq(db, order.order_id),
                    event_type="approved",
                    detail_json={"target_trade_date": target, "decided_by": decided_by, "risk_check": proof},
                )
            )
            if target:
                # 有效期（展示）：目标撮合日收盘
                approval.expires_at = datetime.combine(
                    date.fromisoformat(target), time(15, 0), tzinfo=CHINA_TZ
                ).astimezone(timezone.utc)
        else:
            order.status = "rejected"
            db.add(
                PaperOrderEvent(
                    order_id=order.order_id,
                    seq=_next_order_event_seq(db, order.order_id),
                    event_type="rejected",
                    detail_json={"decided_by": decided_by},
                )
            )
    db.commit()
    db.refresh(approval)
    return {
        "approval_id": approval.id,
        "status": approval.status,
        "order_id": order.order_id if order else None,
        "target_trade_date": order.target_trade_date if order else None,
        "decided_by": decided_by,
        "decided_at": decided_at.isoformat(),
    }


def _expire_order(db: Session, order: PaperOrder, reason: str) -> None:
    order.status = "expired"
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="expired",
            detail_json={"reason": reason},
        )
    )


def _next_ledger_seq(db: Session, account: PaperAccount) -> int:
    """Account-wide monotonic ledger sequence shared with corporate actions."""
    db.flush()
    highest_fill = int(db.query(func.max(PaperFill.ledger_seq)).scalar() or 0)
    seq = max(int(account.ledger_seq or 0), highest_fill) + 1
    account.ledger_seq = seq
    return seq


def _fill_order(
    db: Session,
    account: PaperAccount,
    order: PaperOrder,
    bar: Bar,
    fill_price: float,
    risk_check: dict,
) -> None:
    """成交：写 fill + 现金事件 + 持仓更新 + 订单终态（单事务，Decimal 金额）。"""
    unit_price = money(str(fill_price))
    quantity = order.quantity
    notional = money(unit_price * quantity)
    precise_fees = estimate_fees(order.side, unit_price, quantity)
    if order.side == "buy":
        amount = money(-(notional + precise_fees.total))
        event_type = "buy"
    else:
        amount = money(notional - precise_fees.total)
        event_type = "sell"

    fill_seq = (
        db.query(func.max(PaperFill.fill_seq))
        .filter(PaperFill.order_id == order.order_id)
        .scalar()
        or 0
    ) + 1
    ledger_seq = _next_ledger_seq(db, account)
    db.add(
        PaperFill(
            order_id=order.order_id,
            fill_seq=fill_seq,
            trade_date=bar.date,
            price=unit_price,
            quantity=quantity,
            commission=precise_fees.commission,
            stamp_tax=precise_fees.stamp_tax,
            transfer_fee=precise_fees.transfer_fee,
            ledger_seq=ledger_seq,
        )
    )
    # Legacy JSON shape keeps binary-float numbers at the compatibility exit.
    db.add(
        PaperCashEvent(
            seq=_next_cash_event_seq(db),
            event_type=event_type,
            amount=amount,
            order_id=order.order_id,
            detail_json={"trade_date": bar.date, "price": float(unit_price), "quantity": quantity},
        )
    )
    account.cash = money(account.cash + amount)
    account.revision = int(account.revision or 0) + 1

    pos = (
        db.query(PaperPosition)
        .filter(PaperPosition.stock_code == order.stock_code)
        .one_or_none()
    )
    if order.side == "buy":
        if pos is None:
            pos = PaperPosition(
                stock_code=order.stock_code,
                quantity=0,
                pending_quantity=0,
                avg_cost=Decimal("0.0000"),
                total_cost=Decimal("0.0000"),
            )
            db.add(pos)
        base_cost = legacy_money(pos.total_cost)
        if base_cost == 0 and pos.quantity:
            # Legacy projections only stored the average cost.
            base_cost = money(legacy_money(pos.avg_cost) * pos.quantity)
        pos.quantity += quantity
        pos.total_cost = money(base_cost + notional)
        # Design 9.2: the moving average cost is allocated over listed plus
        # pending (not-yet-listed bonus) shares.
        economic_quantity = pos.quantity + int(pos.pending_quantity or 0)
        pos.avg_cost = (
            money(pos.total_cost / economic_quantity)
            if economic_quantity
            else Decimal("0.0000")
        )
    else:
        if pos is not None:
            base_cost = legacy_money(pos.total_cost)
            if base_cost == 0 and pos.quantity:
                # Legacy projections only stored the average cost.
                base_cost = money(legacy_money(pos.avg_cost) * pos.quantity)
            economic_before = pos.quantity + int(pos.pending_quantity or 0)
            sold_cost = cost_for_sale(base_cost, economic_before, quantity)
            pos.quantity -= quantity
            pos.total_cost = money(max(Decimal("0.0000"), base_cost - sold_cost))
            economic_quantity = pos.quantity + int(pos.pending_quantity or 0)
            if economic_quantity > 0:
                pos.avg_cost = money(pos.total_cost / economic_quantity)
            if pos.quantity <= 0 and int(pos.pending_quantity or 0) <= 0:
                db.delete(pos)

    order.status = "filled"
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="filled",
            detail_json={
                "trade_date": bar.date,
                "price": float(unit_price),
                "quantity": quantity,
                "risk_check": risk_check,
                "fees": {
                    "commission": float(precise_fees.commission),
                    "stamp_tax": float(precise_fees.stamp_tax),
                    "transfer_fee": float(precise_fees.transfer_fee),
                },
            },
        )
    )


def _resolve_target(db: Session, order: PaperOrder) -> str | None:
    """订单撮合窗口：已设置则用之；否则按审批时间解析下一交易日。

    返回 None 表示数据尚未到达（同步滞后/周末），订单保持 approved 等待。
    """
    if order.target_trade_date:
        return order.target_trade_date
    if order.approval_id is None:
        return None
    approval = db.get(ApprovalRecord, order.approval_id)
    if approval is None or approval.decided_at is None:
        return None
    decided = approval.decided_at
    if decided.tzinfo is None:
        decided = decided.replace(tzinfo=timezone.utc)
    return _next_trading_day(db, order.stock_code, decided.astimezone(CHINA_TZ).date())


def _match_one(db: Session, account: PaperAccount, order: PaperOrder) -> str:
    """处理单个 approved 订单，返回 'filled' | 'expired' | 'noop'。"""
    if order.risk_artifact_id is None:
        _expire_order(db, order, "历史委托缺少可核验风险证据，禁止成交")
        return "expired"
    target = _resolve_target(db, order)
    if target is None:
        # 下一交易日数据未到（周末/同步滞后）：等待，不消费窗口
        return "noop"
    order.target_trade_date = target
    now = _now_utc()
    local = now.astimezone(CHINA_TZ)
    target_day = date.fromisoformat(target)
    if target_day < local.date():
        _expire_order(db, order, "一次性撮合窗口已过期")
        return "expired"
    if target_day > local.date() or local.time() < time(15, 30):
        return "noop"
    if session_statuses(db, order.stock_code, target_day, target_day, observed_before=now).get(target_day, False):
        _expire_order(db, order, "目标交易日已确认停牌")
        return "expired"

    bar, prev_close = _find_bar(db, order.stock_code, order.target_trade_date)
    if bar is None:
        # 窗口已过（停牌/缺数据）→ 过期；数据未到 → 稍后再试（noop）
        if session_statuses(db, order.stock_code, target_day, target_day).get(target_day, False):
            _expire_order(db, order, "目标交易日已确认停牌")
            return "expired"
        return "noop"
    if prev_close is None:
        _expire_order(db, order, "缺少前收盘价，无法判定涨跌停")
        return "expired"

    if bar.is_st is None:
        _expire_order(db, order, "缺少目标交易日的历史风险警示状态")
        return "expired"
    limit_pct = price_limit_pct(
        order.stock_code,
        "ST" if bar.is_st else None,
        as_of=date.fromisoformat(order.target_trade_date),
    )

    pos = (
        db.query(PaperPosition)
        .filter(PaperPosition.stock_code == order.stock_code)
        .one_or_none()
    )
    if order.side == "sell":
        available = available_to_sell(
            pos.quantity if pos else 0,
            _bought_today(db, order.stock_code, order.target_trade_date),
        )
        if order.quantity > available:
            _expire_order(db, order, f"T+1 可用不足（可卖 {available}）")
            return "expired"

    notional = money(money(str(bar.open)) * order.quantity)
    precise_fees = estimate_fees(order.side, money(str(bar.open)), order.quantity)
    if order.side == "buy" and money(notional + precise_fees.total) > legacy_money(account.cash):
        _expire_order(db, order, f"现金不足（可用 {legacy_money(account.cash):.2f}）")
        return "expired"

    decision = match_order(
        side=order.side,
        quantity=order.quantity,
        limit_price=order.limit_price,
        bar=bar,
        prev_close=prev_close,
        limit_pct=limit_pct,
    )
    if not decision.fill:
        _expire_order(db, order, decision.reason)
        return "expired"
    try:
        proof = validate_order_risk(db, run_id=order.run_id, risk_artifact_id=order.risk_artifact_id,
                                     stock_code=order.stock_code, side=order.side, quantity=order.quantity,
                                     at=now, stage="fill",
                                     limit_price=float(order.limit_price) if order.limit_price is not None else None,
                                     order_id=order.order_id,
                                     trade_date=target_day, fill_price=decision.fill_price)
    except ValueError as exc:
        _expire_order(db, order, str(exc))
        return "expired"
    _fill_order(db, account, order, bar, decision.fill_price, proof)
    return "filled"


def run_matching_cycle(db: Session) -> dict[str, int]:
    """每日撮合循环：处理全部 approved 订单（确定性、可重入、进程内互斥）。

    这是旧 ``daily_open`` 账户的入口。账户切到 ``intraday_snapshot`` 后必须
    明确调用 :func:`paper.matching.run_intraday_matching_cycle`，绝不能用
    日线 open 价格撮合盘中订单；旧手动 ``/paper/match`` 接口也保持日线语义。
    """
    with _mutating(db):
        account = (
            db.query(PaperAccount)
            .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
            .one_or_none()
        )
        if account is not None and account.execution_mode == "intraday_snapshot":
            raise PaperModeConflict(
                "intraday_snapshot accounts must use run_intraday_matching_cycle"
            )
        return _run_matching_cycle_locked(db)


def _run_matching_cycle_locked(db: Session) -> dict[str, int]:
    ensure_account(db)
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one()
    )
    summary = {"processed": 0, "filled": 0, "expired": 0, "noop": 0}
    if bool(account.paused):
        # Pause is a persisted execution gate for the daily engine too:
        # cancellation and expiry stay available, matching does nothing.
        summary["paused"] = 1
        db.commit()
        return summary
    orders = (
        db.query(PaperOrder)
        .filter(PaperOrder.status == "approved")
        .order_by(PaperOrder.created_at.asc(), PaperOrder.id.asc())
        .all()
    )
    for order in orders:
        outcome = _match_one(db, account, order)
        summary[outcome] += 1
        summary["processed"] += 1
    db.commit()
    # 撮合后运行告警条件检查（US-3.4；同日去重）
    try:
        from app.agent_runtime.alerts import run_alert_checks

        summary["alerts"] = len(run_alert_checks(db))
    except Exception:
        logger.exception("告警检查失败")
    return summary


def list_orders(db: Session, *, status: str | None = None, limit: int = 100) -> list[dict]:
    query = db.query(PaperOrder)
    if status:
        query = query.filter(PaperOrder.status == status)
    rows = query.order_by(PaperOrder.created_at.desc()).limit(limit).all()
    return [
        {
            "order_id": row.order_id,
            "run_id": row.run_id,
            "approval_id": row.approval_id,
            "risk_artifact_id": row.risk_artifact_id,
            "stock_code": row.stock_code,
            "side": row.side,
            "quantity": row.quantity,
            "limit_price": float(row.limit_price) if row.limit_price is not None else None,
            "status": row.status,
            "target_trade_date": row.target_trade_date,
            "trigger_note": row.trigger_note,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def _require_legacy_projection(db: Session) -> None:
    """Fail closed when the legacy shape would silently omit account assets.

    Receivables, pending bonus shares and an incomplete/unresolved valuation
    have no representation in the historical account/attribution payloads, so
    the old endpoints redirect clients to ``GET /api/v1/paper/summary``.
    """

    from app.agent_runtime.paper.errors import PaperIntradayModeIncompatible
    from app.agent_runtime.paper.queries import legacy_projection_incompatibility

    reasons = legacy_projection_incompatibility(db, now=_now_utc())
    if reasons:
        raise PaperIntradayModeIncompatible(
            "legacy projection cannot represent the account "
            f"({', '.join(reasons)}); use GET /api/v1/paper/summary"
        )


def account_state(db: Session) -> dict[str, Any]:
    ensure_account(db)
    _require_legacy_projection(db)
    row = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one()
    )
    positions = [
        {
            "stock_code": p.stock_code,
            "quantity": p.quantity,
            "avg_cost": float(p.avg_cost),
        }
        for p in db.query(PaperPosition).order_by(PaperPosition.stock_code.asc()).all()
    ]
    # Legacy JSON exit: explicitly convert Decimal back to the historical float shape.
    return {
        "account_id": row.account_id,
        "cash": float(row.cash),
        "initial_cash": float(row.initial_cash),
        "positions": positions,
    }


def equity_series(
    db: Session,
    start_date: str,
    end_date: str,
    *,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """每日权益序列：现金（初始 + 累计事件）+ 持仓市值（按日收盘标记）。

    确定性、可审计；用于盘后归因（US-3.3）。
    """
    from collections import defaultdict

    from app.models.models import DailyKline

    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    fills_query = db.query(PaperFill, PaperOrder).join(
        PaperOrder, PaperOrder.order_id == PaperFill.order_id
    )
    if run_id:
        fills_query = fills_query.filter(PaperOrder.run_id == run_id)
    fills = fills_query.all()
    if run_id and not fills:
        return []

    order_ids = {order.order_id for _, order in fills}
    stock_codes = {order.stock_code for _, order in fills}
    days_query = db.query(DailyKline.date).filter(
        DailyKline.date >= start, DailyKline.date <= end
    )
    if stock_codes:
        days_query = days_query.filter(DailyKline.stock_code.in_(stock_codes))
    days = [
        row[0]
        for row in days_query.distinct()
        .order_by(DailyKline.date.asc())
        .all()
    ]
    if not days:
        return []

    cash_query = db.query(PaperCashEvent).filter(
        PaperCashEvent.created_at >= datetime.combine(start, time.min),
        PaperCashEvent.created_at <= datetime.combine(end, time.max),
    )
    if run_id:
        cash_query = cash_query.filter(PaperCashEvent.order_id.in_(order_ids))
    cash_events = cash_query.all()
    cash_by_day: dict[date, float] = defaultdict(float)
    for ev in cash_events:
        if ev.created_at is not None:
            cash_by_day[ev.created_at.date()] += float(ev.amount)

    closes: dict[tuple[str, date], float] = {}
    closes_query = db.query(DailyKline).filter(
        DailyKline.date >= start, DailyKline.date <= end
    )
    if stock_codes:
        closes_query = closes_query.filter(DailyKline.stock_code.in_(stock_codes))
    for kline in closes_query:
        closes[(kline.stock_code, kline.date)] = float(kline.close)

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    cash = float(account.initial_cash) if account else 0.0
    positions: dict[str, int] = {}
    series: list[dict[str, Any]] = []
    for day in days:
        cash += cash_by_day.get(day, 0.0)
        for fill, order in fills:
            if fill.trade_date == day.isoformat():
                delta = fill.quantity if order.side == "buy" else -fill.quantity
                positions[order.stock_code] = positions.get(order.stock_code, 0) + delta
        market_value = sum(
            qty * closes.get((code, day), 0.0)
            for code, qty in positions.items()
            if qty > 0
        )
        series.append(
            {
                "date": day.isoformat(),
                "equity": round(cash + market_value, 4),
                "cash": round(cash, 4),
            }
        )
    return series


def total_costs(db: Session, *, run_id: str | None = None) -> float:
    """累计费用（佣金+印花税+过户费），用于归因 cost_drag。"""
    query = db.query(PaperFill)
    if run_id:
        query = query.join(PaperOrder, PaperOrder.order_id == PaperFill.order_id).filter(
            PaperOrder.run_id == run_id
        )
    rows = query.all()
    return round(
        sum(
            float(f.commission) + float(f.stamp_tax) + float(f.transfer_fee)
            for f in rows
        ),
        4,
    )


def attribution_report(
    db: Session,
    start_date: str,
    end_date: str,
    *,
    benchmark_series: list[float] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """盘后归因：组合权益 vs 基准（sh.000300）分解（US-3.3）。"""
    _require_legacy_projection(db)
    from app.agent_runtime.paper.attribution import decompose_returns

    series = equity_series(db, start_date, end_date, run_id=run_id)
    if len(series) < 2:
        raise ValueError("权益序列不足（区间内无成交或数据缺失）")
    portfolio_values = [s["equity"] for s in series]
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    report = decompose_returns(
        portfolio_values,
        benchmark_series or portfolio_values,  # 基准不可用时的退化（beta=0）
        start_date=start_date,
        end_date=end_date,
        total_cost=total_costs(db, run_id=run_id),
        initial_equity=float(account.initial_cash) if account else 0.0,
    )
    return {
        **report.to_dict(),
        "run_id": run_id,
        "benchmark_available": benchmark_series is not None,
        "equity_series": series,
        "dates": [s["date"] for s in series],
    }


def execution_facts(
    db: Session,
    stock_codes: set[str],
    *,
    now: datetime,
    clock: Any | None = None,
) -> ExecutionFacts:
    """Provider I/O for an order boundary; callers must hold no ledger lock.

    The requested intent is always extended with every retained position,
    active order and outstanding corporate-action entitlement (a receivable
    keeps its security in the settlement set even after the position is sold).
    A confirmation/proposal therefore collects the target plus all retained
    assets, and the polling engine collects positions plus active orders
    instead of the whole market.  ``clock`` is the same injectable clock used
    for the post-fetch judgement.
    """

    from app.agent_runtime.paper.control import cycle_stock_codes
    from app.agent_runtime.paper.evidence import load_execution_facts

    codes = set(stock_codes) | cycle_stock_codes(db)
    if clock is None:
        return load_execution_facts(db, codes, now=now)
    return load_execution_facts(db, codes, now=now, clock=clock)


def preview_manual_order(
    db: Session,
    intent: OrderIntent,
    *,
    actor: str,
    now: datetime | None = None,
    clock: Any | None = None,
) -> Any:
    from app.agent_runtime.paper.orders import preview_manual_order as _preview

    ensure_account(db)
    at = _judgement_before(now, clock)
    facts = execution_facts(db, {intent.stock_code}, now=at, clock=clock)
    return _preview(
        db,
        intent,
        actor=actor,
        facts=facts,
        now=_judgement_after(now, clock),
    )


def confirm_manual_order(
    db: Session,
    intent: OrderIntent,
    *,
    preview_id: str,
    idempotency_key: str,
    actor: str,
    now: datetime | None = None,
    clock: Any | None = None,
) -> Any:
    from app.agent_runtime.paper.orders import confirm_manual_order as _confirm

    ensure_account(db)
    at = _judgement_before(now, clock)
    facts = execution_facts(db, {intent.stock_code}, now=at, clock=clock)
    return _confirm(
        db,
        intent,
        preview_id=preview_id,
        idempotency_key=idempotency_key,
        actor=actor,
        facts=facts,
        now=_judgement_after(now, clock),
    )


def propose_agent_order(
    db: Session,
    intent: OrderIntent,
    *,
    run_id: str,
    risk_artifact_id: int,
    idempotency_key: str,
    actor: str,
    now: datetime | None = None,
    clock: Any | None = None,
) -> Any:
    from app.agent_runtime.paper.orders import propose_intraday_order

    ensure_account(db)
    at = _judgement_before(now, clock)
    facts = execution_facts(db, {intent.stock_code}, now=at, clock=clock)
    return propose_intraday_order(
        db,
        intent,
        run_id=run_id,
        risk_artifact_id=risk_artifact_id,
        idempotency_key=idempotency_key,
        actor=actor,
        facts=facts,
        now=_judgement_after(now, clock),
    )


def cancel_order(
    db: Session,
    order_id: str,
    *,
    actor: str,
    run_id: str | None,
    now: datetime,
) -> Any:
    from app.agent_runtime.paper.orders import cancel_paper_order

    ensure_account(db)
    return cancel_paper_order(db, order_id, actor=actor, run_id=run_id, now=now)


def propose_daily_order(
    db: Session,
    *,
    run_id: str,
    stock_code: str,
    side: str,
    quantity: int,
    risk_artifact_id: int,
    limit_price: Decimal | None,
    trigger_note: str | None,
    actor: str | None,
    vendor: str,
) -> dict[str, Any]:
    """Legacy daily proposal (kept as the only writer for daily_open orders).

    An implicit/explicit ``daily_open`` request on an account that has already
    switched to intraday execution is rejected with ``paper_mode_conflict``;
    the server never changes the old client's order semantics.
    """

    from app.models.models import Stock

    if run_id is None:
        raise ValueError("缺少 run 上下文（模拟盘订单必须关联 run）")
    error = validate_order(side, quantity)
    if error:
        raise ValueError(error)

    # Materialize the default account before taking the account lock: a
    # pristine DB is no longer initialized by the read endpoints.
    ensure_account(db)
    with _mutating(db):
        try:
            account = (
                db.query(PaperAccount)
                .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
                .one_or_none()
            )
            if account is not None and bool(account.paused):
                raise PaperPaused()
            if account is not None and account.execution_mode != "daily_open":
                raise PaperModeConflict(
                    "daily_open proposal cannot be made on an intraday account"
                )
            stock = (
                db.query(Stock).filter(Stock.code == stock_code).one_or_none()
            )
            if stock is None:
                raise ValueError(f"未找到股票 {stock_code}")
            proof = validate_order_risk(
                db,
                run_id=run_id,
                risk_artifact_id=risk_artifact_id,
                stock_code=stock_code,
                side=side,
                quantity=quantity,
                limit_price=float(limit_price) if limit_price is not None else None,
                at=_now_utc(),
                stage="propose",
            )

            order_id = f"po-{uuid4().hex[:12]}"
            order = PaperOrder(
                order_id=order_id,
                run_id=run_id,
                source="agent",
                execution_mode="daily_open",
                order_type="limit",
                stock_code=stock_code,
                side=side,
                quantity=quantity,
                risk_artifact_id=risk_artifact_id,
                limit_price=limit_price,
                status="pending_approval",
                trigger_note=trigger_note,
            )
            db.add(order)
            db.flush()
            approval = ApprovalRecord(
                run_id=run_id,
                action="paper.order",
                summary=f"{side} {quantity} 股 {stock_code}",
                direction=side,
                target_position_pct=proof["assessment"]["projected_weights"].get(
                    stock_code, 0
                ),
                risk_summary=(
                    "风险复核通过；获批后在下一交易日日线核验完成时，以开盘价"
                    "模拟记账，成交前再次复核"
                ),
                status="pending",
            )
            db.add(approval)
            db.flush()
            order.approval_id = approval.id
            db.add(
                PaperOrderEvent(
                    order_id=order_id,
                    seq=1,
                    event_type="proposed",
                    detail_json={
                        "side": side,
                        "quantity": quantity,
                        "limit_price": (
                            float(limit_price) if limit_price is not None else None
                        ),
                        "stock_code": stock_code,
                        "risk_check": proof,
                        "proposed_by": actor or "internal",
                    },
                )
            )
            db.commit()
        except Exception:
            db.rollback()
            raise
    return {
        "source_id": f"paper-order:{order_id}",
        "as_of": _now_utc(),
        "vendor": vendor,
        "order_id": order_id,
        "approval_id": approval.id,
        "status": "pending_approval",
        "stock_code": stock_code,
        "side": side,
        "quantity": quantity,
        # Legacy daily JSON exit keeps its historical float shape.
        "limit_price": float(limit_price) if limit_price is not None else None,
        "risk_artifact_id": risk_artifact_id,
        "note": "订单已入模拟盘，等待人工审批；审批后下一交易日开盘价撮合",
    }


def pre_market_plan(db: Session) -> dict[str, Any]:
    """盘前计划：待批/已批订单（目标窗口、触发条件）快照（US-3.3）。"""
    from datetime import datetime, timezone

    orders = (
        db.query(PaperOrder)
        .filter(PaperOrder.status.in_(("pending_approval", "approved")))
        .order_by(PaperOrder.created_at.asc())
        .all()
    )
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "orders": [
            {
                "order_id": o.order_id,
                "run_id": o.run_id,
                "stock_code": o.stock_code,
                "side": o.side,
                "quantity": o.quantity,
                "limit_price": float(o.limit_price) if o.limit_price is not None else None,
                "status": o.status,
                "target_trade_date": o.target_trade_date,
                "trigger_note": o.trigger_note,
            }
            for o in orders
        ],
    }
