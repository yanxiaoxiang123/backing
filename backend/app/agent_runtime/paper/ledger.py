"""Composable paper-ledger accounting primitives and unified replay.

Design 6.2/8/9.  This module is the only place that turns a trade into its
accounting facts:

* cash is rebuilt from cash events only (buy/sell events carry the fee-free
  notional, a separate ``fee`` event carries the sum of fees);
* freezes are rebuilt from order events (``activated`` /
  ``reservation_released``) and never write a cash event;
* fills and corporate-action stages share the account-wide ``ledger_seq`` so a
  single replay can rebuild listed/pending shares, cost pools, receivables and
  cash deterministically;
* write primitives never commit and never touch the network.  Callers must
  already hold the account lock and an outer transaction (Tasks 5-7 compose
  ``reserve_order`` / ``release_reservation`` / ``record_fill``).
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import (
    AccountFacts,
    HoldingFacts,
    OrderIntent,
    ReplayAudit,
    ReplayState,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import PaperOrderNotExecutable
from app.agent_runtime.paper.money import ZERO, estimate_fees, legacy_money, money
from app.models.agent_runtime import ApprovalRecord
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
)
from app.services.market_data import naive_utc

DEFAULT_ACCOUNT_ID = "default"
SHANGHAI = ZoneInfo("Asia/Shanghai")
#: Cash replay differences up to one cent are tolerated; anything larger fails.
CASH_TOLERANCE = Decimal("0.0100")

__all__ = [
    "CASH_TOLERANCE",
    "DEFAULT_ACCOUNT_ID",
    "UnsequencedPaperFill",
    "audit_paper_ledger",
    "average_cost",
    "cost_for_sale",
    "economic_quantity",
    "next_cash_event_seq",
    "next_ledger_seq",
    "read_account_facts",
    "record_fill",
    "release_reservation",
    "replay_paper_ledger",
    "reserve_order",
]


# ---------------------------------------------------------------------------
# time / account helpers
# ---------------------------------------------------------------------------


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("paper ledger timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _shanghai_date(value: datetime) -> date:
    return _aware_utc(value).astimezone(SHANGHAI).date()


def _load_account(db: Session) -> PaperAccount:
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        raise PaperOrderNotExecutable("paper account is not initialized")
    return account


def _next_order_event_seq(db: Session, order_id: str) -> int:
    db.flush()
    highest = (
        db.query(func.max(PaperOrderEvent.seq))
        .filter(PaperOrderEvent.order_id == order_id)
        .scalar()
        or 0
    )
    return int(highest) + 1


def _next_cash_event_seq(db: Session) -> int:
    db.flush()
    return int(db.query(func.max(PaperCashEvent.seq)).scalar() or 0) + 1


def next_cash_event_seq(db: Session) -> int:
    """Public allocator for append-only cash events (caller holds the lock)."""
    return _next_cash_event_seq(db)


def _next_ledger_seq(db: Session, account: PaperAccount) -> int:
    """Account-wide monotonic sequence shared with corporate-action stages."""
    db.flush()
    highest_fill = int(db.query(func.max(PaperFill.ledger_seq)).scalar() or 0)
    highest_action = int(
        db.query(func.max(PaperCorporateActionEvent.ledger_seq)).scalar() or 0
    )
    seq = max(int(account.ledger_seq or 0), highest_fill, highest_action) + 1
    account.ledger_seq = seq
    return seq


def next_ledger_seq(db: Session) -> int:
    """Account-wide sequence for a corporate stage, shared with fills.

    Corporate stages and fills must use one ordering: settlement runs before
    matching on the same day, so its lower sequence replays before that day's
    fills.
    """
    return _next_ledger_seq(db, _load_account(db))


def _bought_today(db: Session, stock_code: str, now: datetime) -> int:
    """Same-day buy fills only; bonus shares listed by a company action are not buys."""
    db.flush()
    total = (
        db.query(func.coalesce(func.sum(PaperFill.quantity), 0))
        .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
        .filter(
            PaperOrder.stock_code == stock_code,
            PaperOrder.side == "buy",
            PaperFill.trade_date == _shanghai_date(now).isoformat(),
        )
        .scalar()
        or 0
    )
    return int(total)


def _position_total_cost(position: PaperPosition) -> Decimal:
    """``total_cost`` is authoritative; legacy rows only stored ``avg_cost``."""
    total = legacy_money(position.total_cost)
    listed = int(position.quantity or 0)
    if total == 0 and listed > 0:
        total = money(legacy_money(position.avg_cost) * listed)
    return total


def _economic_quantity(listed: int, pending: int) -> int:
    return max(0, int(listed) + int(pending))


def economic_quantity(listed: int, pending: int) -> int:
    """Listed plus pending shares: the bonus-inclusive economic holding."""
    return _economic_quantity(listed, pending)


def _average_cost(total_cost: Decimal, listed: int, pending: int) -> Decimal:
    economic = _economic_quantity(listed, pending)
    if economic <= 0:
        return ZERO
    return money(total_cost / economic)


def average_cost(total_cost: Decimal, listed: int, pending: int) -> Decimal:
    """One cost pool spreads over listed and pending shares (never changes on bonus)."""
    return _average_cost(total_cost, listed, pending)


def cost_for_sale(total_cost: Decimal, economic: int, quantity: int) -> Decimal:
    """Allocate a partial sale over the whole economic cost pool at four places.

    Shared by the intraday primitive, the legacy daily fill path and (with the
    same formula) the migration backfill.  The final economic share releases
    whatever remainder is left, so the pool never retains a sub-cent residue
    after a full liquidation.
    """
    if quantity <= 0:
        return ZERO
    if economic <= 0 or quantity >= economic:
        return total_cost
    return money(total_cost * quantity / economic)


def _position(db: Session, stock_code: str) -> PaperPosition | None:
    return (
        db.query(PaperPosition)
        .filter(PaperPosition.stock_code == stock_code)
        .one_or_none()
    )


# ---------------------------------------------------------------------------
# account facts
# ---------------------------------------------------------------------------


def _receivable_from_events(db: Session) -> Decimal:
    receivable = ZERO
    events = db.query(PaperCorporateActionEvent).order_by(
        PaperCorporateActionEvent.ledger_seq.asc(),
        PaperCorporateActionEvent.id.asc(),
    )
    for event in events:
        if event.stage == "ex_date_receivable":
            receivable = money(receivable + legacy_money(event.cash_amount))
        elif event.stage == "cash_settled":
            receivable = money(max(ZERO, receivable - legacy_money(event.cash_amount)))
    return receivable


def read_account_facts(db: Session, *, now: datetime) -> AccountFacts:
    """Read the current materialized account facts (no writes, no commits)."""
    _aware_utc(now)
    account = _load_account(db)

    listed_positions: dict[str, HoldingFacts] = {}
    pending_positions: dict[str, int] = {}
    cost_pool: dict[str, Decimal] = {}
    for position in db.query(PaperPosition).order_by(PaperPosition.stock_code.asc()):
        listed = int(position.quantity or 0)
        pending = int(position.pending_quantity or 0)
        total_cost = _position_total_cost(position)
        listed_positions[position.stock_code] = HoldingFacts(
            listed_quantity=listed,
            pending_quantity=pending,
            total_cost=total_cost,
            avg_cost=_average_cost(total_cost, listed, pending),
        )
        if pending > 0:
            pending_positions[position.stock_code] = pending
        if total_cost > 0:
            cost_pool[position.stock_code] = total_cost

    active_reservations: dict[str, Decimal] = {}
    active_share_reservations: dict[str, tuple[str, int]] = {}
    reservations = db.query(PaperOrderReservation).filter(
        PaperOrderReservation.status == "active"
    )
    for reservation in reservations:
        cash_reserved = money(reservation.cash_reserved)
        if cash_reserved > 0:
            active_reservations[reservation.order_id] = cash_reserved
    for reservation, order in (
        db.query(PaperOrderReservation, PaperOrder)
        .join(PaperOrder, PaperOrder.order_id == PaperOrderReservation.order_id)
        .filter(PaperOrderReservation.status == "active")
    ):
        shares_reserved = int(reservation.shares_reserved or 0)
        if shares_reserved > 0:
            active_share_reservations[reservation.order_id] = (
                order.stock_code,
                shares_reserved,
            )

    today = _shanghai_date(now).isoformat()
    bought_today = {
        stock_code: int(quantity)
        for stock_code, quantity in (
            db.query(PaperOrder.stock_code, func.sum(PaperFill.quantity))
            .join(PaperFill, PaperFill.order_id == PaperOrder.order_id)
            .filter(
                PaperOrder.side == "buy",
                PaperFill.trade_date == today,
            )
            .group_by(PaperOrder.stock_code)
            .all()
        )
        if quantity
    }

    return AccountFacts(
        account_id=account.account_id,
        revision=int(account.revision or 0),
        cash=money(account.cash),
        initial_cash=money(account.initial_cash),
        receivable=_receivable_from_events(db),
        listed_positions=listed_positions,
        pending_positions=pending_positions,
        cost_pool=cost_pool,
        active_reservations=active_reservations,
        active_share_reservations=active_share_reservations,
        bought_today=bought_today,
    )


# ---------------------------------------------------------------------------
# write primitives (caller holds the lock and transaction)
# ---------------------------------------------------------------------------


def _active_cash_reserved(db: Session, *, exclude_order_id: str | None = None) -> Decimal:
    query = db.query(func.coalesce(func.sum(PaperOrderReservation.cash_reserved), 0)).filter(
        PaperOrderReservation.status == "active"
    )
    if exclude_order_id is not None:
        query = query.filter(PaperOrderReservation.order_id != exclude_order_id)
    return money(query.scalar() or 0)


def _active_shares_reserved(
    db: Session, stock_code: str, *, exclude_order_id: str | None = None
) -> int:
    query = (
        db.query(func.coalesce(func.sum(PaperOrderReservation.shares_reserved), 0))
        .join(PaperOrder, PaperOrder.order_id == PaperOrderReservation.order_id)
        .filter(
            PaperOrderReservation.status == "active",
            PaperOrder.stock_code == stock_code,
        )
    )
    if exclude_order_id is not None:
        query = query.filter(PaperOrderReservation.order_id != exclude_order_id)
    return int(query.scalar() or 0)


def reserve_order(
    db: Session, order: PaperOrder, *, now: datetime
) -> PaperOrderReservation:
    """Freeze cash (buy) or sellable shares (sell); never a cash flow.

    Idempotent for an already active reservation.  The caller owns the
    transaction and must hold the account lock.
    """
    _aware_utc(now)
    db.flush()
    account = _load_account(db)
    if order.execution_mode != "intraday_snapshot":
        raise PaperOrderNotExecutable(
            "reservation primitives require an intraday_snapshot order"
        )
    if order.limit_price is None:
        raise PaperOrderNotExecutable("intraday orders require a limit price")
    limit_price = money(order.limit_price)
    if limit_price <= 0:
        raise PaperOrderNotExecutable("intraday limit price must be positive")
    quantity = int(order.quantity or 0)
    if quantity <= 0:
        raise PaperOrderNotExecutable("order quantity must be positive")

    existing = (
        db.query(PaperOrderReservation)
        .filter(PaperOrderReservation.order_id == order.order_id)
        .one_or_none()
    )
    if existing is not None:
        if existing.status == "active":
            return existing
        raise PaperOrderNotExecutable(
            f"reservation for {order.order_id} was already released"
        )

    if order.side == "buy":
        fees = estimate_fees("buy", limit_price, quantity)
        cash_reserved = money(limit_price * quantity + fees.total)
        shares_reserved = 0
        available_cash = money(money(account.cash) - _active_cash_reserved(db))
        if cash_reserved > available_cash:
            raise PaperOrderNotExecutable(
                "insufficient available cash for reservation: "
                f"required={cash_reserved} available={available_cash}"
            )
    elif order.side == "sell":
        cash_reserved = ZERO
        shares_reserved = quantity
        position = _position(db, order.stock_code)
        listed = int(position.quantity or 0) if position is not None else 0
        available = (
            listed
            - _bought_today(db, order.stock_code, now)
            - _active_shares_reserved(db, order.stock_code)
        )
        if shares_reserved > available:
            raise PaperOrderNotExecutable(
                "insufficient sellable shares for reservation: "
                f"required={shares_reserved} available={max(0, available)}"
            )
    else:
        raise PaperOrderNotExecutable(f"unsupported order side: {order.side!r}")

    reservation = PaperOrderReservation(
        order_id=order.order_id,
        cash_reserved=cash_reserved,
        shares_reserved=shares_reserved,
        status="active",
    )
    db.add(reservation)
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="activated",
            detail_json={
                "reservation": "created",
                "cash_reserved": format(cash_reserved, "f"),
                "shares_reserved": shares_reserved,
                "reason": "activation",
            },
        )
    )
    account.revision = int(account.revision or 0) + 1
    db.flush()
    return reservation


def release_reservation(
    db: Session, order: PaperOrder, *, reason: str, now: datetime
) -> None:
    """Release an active freeze and append the audit event; idempotent."""
    _aware_utc(now)
    db.flush()
    reservation = (
        db.query(PaperOrderReservation)
        .filter(PaperOrderReservation.order_id == order.order_id)
        .one_or_none()
    )
    if reservation is None or reservation.status == "released":
        return
    account = _load_account(db)
    reservation.status = "released"
    reservation.released_at = naive_utc(now)
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="reservation_released",
            detail_json={
                "reservation": "released",
                "reason": reason,
                "cash_reserved": format(money(reservation.cash_reserved), "f"),
                "shares_reserved": int(reservation.shares_reserved or 0),
            },
        )
    )
    account.revision = int(account.revision or 0) + 1
    db.flush()


def _apply_position_fill(
    db: Session, order: PaperOrder, price: Decimal, quantity: int, now: datetime
) -> PaperPosition | None:
    """Apply the cost-pool/quantity projection for one fill."""
    position = _position(db, order.stock_code)
    if order.side == "buy":
        if position is None:
            position = PaperPosition(
                stock_code=order.stock_code,
                quantity=0,
                pending_quantity=0,
                avg_cost=ZERO,
                total_cost=ZERO,
            )
            db.add(position)
            db.flush()
        base_cost = _position_total_cost(position)
        position.quantity = int(position.quantity or 0) + quantity
        position.total_cost = money(base_cost + money(price * quantity))
        position.avg_cost = _average_cost(
            position.total_cost,
            int(position.quantity or 0),
            int(position.pending_quantity or 0),
        )
        return position

    if position is None:
        raise PaperOrderNotExecutable("cannot sell a security with no position")
    listed = int(position.quantity or 0)
    pending = int(position.pending_quantity or 0)
    if quantity > listed:
        raise PaperOrderNotExecutable(
            f"cannot sell {quantity} shares with only {listed} listed"
        )
    if quantity > listed - _bought_today(db, order.stock_code, now):
        raise PaperOrderNotExecutable("T+1: same-day buy shares are not sellable")

    total_cost = _position_total_cost(position)
    economic = _economic_quantity(listed, pending)
    sold_cost = cost_for_sale(total_cost, economic, quantity)
    position.quantity = listed - quantity
    remaining_cost = money(max(ZERO, total_cost - sold_cost))
    remaining_economic = _economic_quantity(position.quantity, pending)
    if remaining_economic <= 0:
        db.delete(position)
        return None
    position.total_cost = remaining_cost
    position.avg_cost = _average_cost(remaining_cost, position.quantity, pending)
    return position


def record_fill(
    db: Session,
    order: PaperOrder,
    *,
    price: Decimal,
    quote_id: int,
    risk_check_id: int,
    now: datetime,
) -> PaperFill:
    """Settle one whole intraday fill atomically inside the caller's transaction.

    Consumes the active manual authorization, releases the freeze, writes the
    fee-free notional and fee cash events, updates the cost pool and appends
    order events.  Nothing is committed here.
    """
    _aware_utc(now)
    unit_price = money(price)
    if unit_price <= 0:
        raise PaperOrderNotExecutable("fill price must be positive")
    # Defence in depth: the limit comes from the persisted order, but a caller
    # that bypassed ``reserve_order`` (or a corrupted row) must never settle a
    # fill outside the authorized limit band.
    if order.limit_price is None:
        raise PaperOrderNotExecutable("intraday fills require a limit price")
    limit = money(order.limit_price)
    if limit <= 0:
        raise PaperOrderNotExecutable("fill limit price must be positive")
    if order.side == "buy" and unit_price > limit:
        raise PaperOrderNotExecutable(
            "fill price is above the buy limit price"
        )
    if order.side == "sell" and unit_price < limit:
        raise PaperOrderNotExecutable(
            "fill price is below the sell limit price"
        )
    db.flush()
    account = _load_account(db)
    quantity = int(order.quantity or 0)
    if quantity <= 0:
        raise PaperOrderNotExecutable("order quantity must be positive")
    if order.execution_mode != "intraday_snapshot":
        raise PaperOrderNotExecutable("record_fill only settles intraday orders")
    if order.status != "open":
        raise PaperOrderNotExecutable(
            f"order {order.order_id} is not open (status={order.status!r})"
        )

    authorization = (
        db.query(PaperOrderAuthorization)
        .filter(PaperOrderAuthorization.order_id == order.order_id)
        .one_or_none()
    )
    if authorization is None or authorization.status != "active":
        raise PaperOrderNotExecutable(
            f"order {order.order_id} has no active manual authorization"
        )
    if (
        authorization.expires_at is not None
        and authorization.expires_at <= naive_utc(now)
    ):
        raise PaperOrderNotExecutable("manual authorization has expired")
    expected = economic_fingerprint(
        OrderIntent(
            order.stock_code,
            order.side,
            quantity,
            money(order.limit_price),
        )
    )
    if authorization.params_fingerprint != expected:
        raise PaperOrderNotExecutable(
            "manual authorization does not match the order parameters"
        )

    if (
        db.query(PaperFill)
        .filter(PaperFill.order_id == order.order_id)
        .first()
        is not None
    ):
        raise PaperOrderNotExecutable(
            f"order {order.order_id} already has a fill"
        )

    reservation = (
        db.query(PaperOrderReservation)
        .filter(PaperOrderReservation.order_id == order.order_id)
        .one_or_none()
    )
    if reservation is None or reservation.status != "active":
        raise PaperOrderNotExecutable(
            f"order {order.order_id} has no active reservation"
        )

    fees = estimate_fees(order.side, unit_price, quantity)
    notional = money(unit_price * quantity)
    ledger_seq = _next_ledger_seq(db, account)
    fill = PaperFill(
        order_id=order.order_id,
        fill_seq=1,
        trade_date=_shanghai_date(now).isoformat(),
        price=unit_price,
        quantity=quantity,
        commission=fees.commission,
        stamp_tax=fees.stamp_tax,
        transfer_fee=fees.transfer_fee,
        ledger_seq=ledger_seq,
        authorization_id=authorization.id,
        risk_check_id=risk_check_id,
        quote_evidence_id=quote_id,
    )
    db.add(fill)
    # Flush now so unique constraints surface before projections are touched.
    db.flush()

    _apply_position_fill(db, order, unit_price, quantity, now)

    if order.side == "buy":
        cash_event_type = "buy"
        cash_amount = money(-notional)
        cash_delta = money(-(notional + fees.total))
    else:
        cash_event_type = "sell"
        cash_amount = money(notional)
        cash_delta = money(notional - fees.total)
    db.add(
        PaperCashEvent(
            seq=_next_cash_event_seq(db),
            event_type=cash_event_type,
            amount=cash_amount,
            order_id=order.order_id,
            detail_json={
                "trade_date": fill.trade_date,
                "price": format(unit_price, "f"),
                "quantity": quantity,
                "ledger_seq": ledger_seq,
            },
        )
    )
    if fees.total > 0:
        db.add(
            PaperCashEvent(
                seq=_next_cash_event_seq(db),
                event_type="fee",
                amount=money(-fees.total),
                order_id=order.order_id,
                detail_json={
                    "commission": format(fees.commission, "f"),
                    "stamp_tax": format(fees.stamp_tax, "f"),
                    "transfer_fee": format(fees.transfer_fee, "f"),
                    "fee_version": fees.fee_version,
                    "ledger_seq": ledger_seq,
                },
            )
        )

    settled_cash = money(money(account.cash) + cash_delta)
    if settled_cash < 0:
        raise PaperOrderNotExecutable("fill would make account cash negative")
    account.cash = settled_cash

    authorization.status = "consumed"
    reservation.status = "released"
    reservation.released_at = naive_utc(now)
    order.status = "filled"
    # An agent proposal's approval card must reach its terminal state with the
    # fill; it can never be presented for another approval.
    if order.approval_id is not None:
        approval = db.get(ApprovalRecord, order.approval_id)
        if approval is not None:
            if approval.status == "pending":
                approval.status = "approved"
            if approval.decided_by is None:
                approval.decided_by = "paper-engine"
                approval.decided_at = naive_utc(now)
            note = "委托已成交，人工授权已消费"
            approval.risk_summary = (
                f"{approval.risk_summary}；{note}"
                if approval.risk_summary and note not in approval.risk_summary
                else (approval.risk_summary or note)
            )

    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="authorization_consumed",
            detail_json={
                "authorization_id": authorization.id,
                "params_fingerprint": authorization.params_fingerprint,
            },
        )
    )
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="reservation_released",
            detail_json={
                "reservation": "released",
                "reason": "filled",
                "cash_reserved": format(money(reservation.cash_reserved), "f"),
                "shares_reserved": int(reservation.shares_reserved or 0),
            },
        )
    )
    db.add(
        PaperOrderEvent(
            order_id=order.order_id,
            seq=_next_order_event_seq(db, order.order_id),
            event_type="filled",
            detail_json={
                "trade_date": fill.trade_date,
                "price": format(unit_price, "f"),
                "quantity": quantity,
                "ledger_seq": ledger_seq,
                "quote_evidence_id": quote_id,
                "risk_check_id": risk_check_id,
                "fees": {
                    "commission": format(fees.commission, "f"),
                    "stamp_tax": format(fees.stamp_tax, "f"),
                    "transfer_fee": format(fees.transfer_fee, "f"),
                    "total": format(fees.total, "f"),
                    "fee_version": fees.fee_version,
                },
            },
        )
    )
    account.revision = int(account.revision or 0) + 1
    db.flush()
    return fill


# ---------------------------------------------------------------------------
# unified replay and reconciliation
# ---------------------------------------------------------------------------


def _order_events(db: Session) -> list[PaperOrderEvent]:
    return (
        db.query(PaperOrderEvent)
        .order_by(PaperOrderEvent.id.asc())
        .all()
    )


class UnsequencedPaperFill(ValueError):
    """A fill row has no account-wide ``ledger_seq``.

    The replay cannot place it causally among corporate-action stages, and a
    fabricated fallback sequence would silently invent an accounting order.
    """

    def __init__(self, order_id: str) -> None:
        super().__init__(f"fill for order {order_id} has no ledger_seq")
        self.order_id = order_id


def _replay_reservations(events: list[PaperOrderEvent]) -> dict[str, Decimal]:
    reservations: dict[str, Decimal] = {}
    for event in events:
        detail = event.detail_json or {}
        if not isinstance(detail, dict):
            continue
        marker = detail.get("reservation")
        if marker == "created":
            cash = money(detail.get("cash_reserved", "0"))
            if cash > 0:
                reservations[event.order_id] = cash
            else:
                reservations.pop(event.order_id, None)
        elif marker == "released":
            reservations.pop(event.order_id, None)
    return reservations


def _replay_share_reservations(events: list[PaperOrderEvent]) -> dict[str, int]:
    """Sell-side freezes, reconstructed from the same order events."""
    reservations: dict[str, int] = {}
    for event in events:
        detail = event.detail_json or {}
        if not isinstance(detail, dict):
            continue
        marker = detail.get("reservation")
        if marker == "created":
            shares = int(detail.get("shares_reserved", 0) or 0)
            if shares > 0:
                reservations[event.order_id] = shares
            else:
                reservations.pop(event.order_id, None)
        elif marker == "released":
            reservations.pop(event.order_id, None)
    return reservations


def replay_paper_ledger(db: Session) -> ReplayState:
    """Rebuild the ledger from append-only events; never calls a provider."""
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    cash = money(account.initial_cash) if account is not None else ZERO
    for event in db.query(PaperCashEvent).order_by(
        PaperCashEvent.seq.asc(), PaperCashEvent.id.asc()
    ):
        cash = money(cash + legacy_money(event.amount))

    operations: list[tuple[int, int, Any]] = []
    for fill, order in (
        db.query(PaperFill, PaperOrder)
        .join(PaperOrder, PaperOrder.order_id == PaperFill.order_id)
        .all()
    ):
        if fill.ledger_seq is None:
            # Never invent an ordering: an unsequenced fill means the ledger
            # cannot be replayed causally (migration backfill missing).
            raise UnsequencedPaperFill(order.order_id)
        sequence = int(fill.ledger_seq)
        operations.append((sequence, 1, ("fill", fill, order)))
    for event in db.query(PaperCorporateActionEvent).all():
        operations.append((int(event.ledger_seq), 0, ("corporate", event)))
    operations.sort(key=lambda item: (item[0], item[1]))
    entitlement_codes = {
        entitlement.business_key: entitlement.stock_code
        for entitlement in db.query(PaperCorporateEntitlement).all()
    }

    listed: dict[str, int] = {}
    pending: dict[str, int] = {}
    costs: dict[str, Decimal] = {}
    receivable = ZERO
    last_ledger_seq = 0

    for sequence, _kind, payload in operations:
        if payload[0] == "fill":
            _, fill, order = payload
            last_ledger_seq = max(last_ledger_seq, sequence)
            code = order.stock_code
            quantity = int(fill.quantity or 0)
            price = legacy_money(fill.price)
            listed_qty = listed.get(code, 0)
            pending_qty = pending.get(code, 0)
            total_cost = costs.get(code, ZERO)
            if order.side == "buy":
                listed[code] = listed_qty + quantity
                costs[code] = money(total_cost + money(price * quantity))
            else:
                economic = _economic_quantity(listed_qty, pending_qty)
                sold_cost = cost_for_sale(total_cost, economic, quantity)
                remaining_listed = max(0, listed_qty - quantity)
                remaining_cost = money(max(ZERO, total_cost - sold_cost))
                if remaining_listed <= 0 and pending_qty <= 0:
                    listed.pop(code, None)
                    pending.pop(code, None)
                    costs.pop(code, None)
                else:
                    listed[code] = remaining_listed
                    costs[code] = remaining_cost
        else:
            _, event = payload
            last_ledger_seq = max(last_ledger_seq, int(event.ledger_seq))
            cash_amount = legacy_money(event.cash_amount)
            shares_delta = int(event.shares_delta or 0)
            # The business key is not the stock code; resolve it from the
            # entitlement snapshot without any external call.
            stock_code = entitlement_codes.get(event.business_key, event.business_key)
            if event.stage == "ex_date_receivable":
                receivable = money(receivable + cash_amount)
                pending[stock_code] = pending.get(stock_code, 0) + shares_delta
                costs.setdefault(stock_code, ZERO)
            elif event.stage == "cash_settled":
                # Cash arrives through its linked ``dividend`` cash event; the
                # stage only retires the receivable, so it can never count twice.
                receivable = money(max(ZERO, receivable - cash_amount))
            elif event.stage == "shares_listed":
                pending_qty = pending.get(stock_code, 0)
                listed[stock_code] = listed.get(stock_code, 0) + shares_delta
                remaining_pending = max(0, pending_qty - shares_delta)
                if remaining_pending:
                    pending[stock_code] = remaining_pending
                else:
                    pending.pop(stock_code, None)
                costs.setdefault(stock_code, ZERO)

    for code in [code for code, quantity in listed.items() if quantity <= 0]:
        listed.pop(code, None)
    for code in [code for code, quantity in pending.items() if quantity <= 0]:
        pending.pop(code, None)
    active_codes = set(listed) | set(pending)
    total_costs = {
        code: costs.get(code, ZERO)
        for code in active_codes
        if costs.get(code, ZERO) > 0
    }

    return ReplayState(
        cash=cash,
        listed_quantities=listed,
        pending_quantities=pending,
        total_costs=total_costs,
        receivable=receivable,
        reservations=_replay_reservations(_order_events(db)),
        last_ledger_seq=last_ledger_seq,
    )


def audit_paper_ledger(db: Session) -> ReplayAudit:
    """Compare materialized projections with a pure replay of the events.

    Any cash difference above one cent, any share mismatch and any cost,
    freeze or receivable difference fails the audit.  ``blockers`` record
    conditions that make the replay itself untrustworthy.
    """
    differences: list[str] = []
    blockers: list[str] = []
    try:
        state = replay_paper_ledger(db)
    except UnsequencedPaperFill as exc:
        return ReplayAudit(
            ok=False, blockers=(f"unsequenced_fill:{exc.order_id}",)
        )
    except Exception as exc:  # replay must report corruption, not crash callers
        return ReplayAudit(ok=False, blockers=(f"replay_failed: {exc}",))

    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        return ReplayAudit(ok=False, blockers=("account_missing",))

    cash_difference = abs(money(account.cash) - state.cash)
    if cash_difference > CASH_TOLERANCE:
        differences.append(
            f"cash: materialized={money(account.cash)} replayed={state.cash}"
        )

    materialized: dict[str, tuple[int, int, Decimal]] = {}
    for position in db.query(PaperPosition).all():
        listed = int(position.quantity or 0)
        pending = int(position.pending_quantity or 0)
        total_cost = _position_total_cost(position)
        if listed == 0 and pending == 0 and total_cost == 0:
            continue
        materialized[position.stock_code] = (listed, pending, total_cost)
    for code in sorted(
        set(materialized)
        | set(state.listed_quantities)
        | set(state.pending_quantities)
    ):
        listed, pending, total_cost = materialized.get(code, (0, 0, ZERO))
        replayed_listed = state.listed_quantities.get(code, 0)
        replayed_pending = state.pending_quantities.get(code, 0)
        replayed_cost = state.total_costs.get(code, ZERO)
        if listed != replayed_listed:
            differences.append(
                f"quantity:{code}: materialized={listed} replayed={replayed_listed}"
            )
        if pending != replayed_pending:
            differences.append(
                f"pending:{code}: materialized={pending} replayed={replayed_pending}"
            )
        if total_cost != replayed_cost:
            differences.append(
                f"cost:{code}: materialized={total_cost} replayed={replayed_cost}"
            )

    materialized_reservations: dict[str, Decimal] = {}
    for reservation in db.query(PaperOrderReservation).filter(
        PaperOrderReservation.status == "active"
    ):
        cash_reserved = money(reservation.cash_reserved)
        if cash_reserved > 0:
            materialized_reservations[reservation.order_id] = cash_reserved
    for order_id in sorted(
        set(materialized_reservations) | set(state.reservations)
    ):
        materialized_cash = materialized_reservations.get(order_id, ZERO)
        replayed_cash = state.reservations.get(order_id, ZERO)
        if materialized_cash != replayed_cash:
            differences.append(
                "reservation:"
                f"{order_id}: materialized={materialized_cash} replayed={replayed_cash}"
            )

    replayed_share_reservations = _replay_share_reservations(_order_events(db))
    materialized_share_reservations: dict[str, int] = {}
    for reservation in db.query(PaperOrderReservation).filter(
        PaperOrderReservation.status == "active"
    ):
        shares_reserved = int(reservation.shares_reserved or 0)
        if shares_reserved > 0:
            materialized_share_reservations[reservation.order_id] = shares_reserved
    for order_id in sorted(
        set(materialized_share_reservations) | set(replayed_share_reservations)
    ):
        materialized_shares = materialized_share_reservations.get(order_id, 0)
        replayed_shares = replayed_share_reservations.get(order_id, 0)
        if materialized_shares != replayed_shares:
            differences.append(
                "reservation_shares:"
                f"{order_id}: materialized={materialized_shares} "
                f"replayed={replayed_shares}"
            )

    materialized_receivable = money(
        sum(
            (money(entitlement.receivable_cash) for entitlement in
             db.query(PaperCorporateEntitlement).all()),
            ZERO,
        )
    )
    if materialized_receivable != state.receivable:
        differences.append(
            "receivable: "
            f"materialized={materialized_receivable} replayed={state.receivable}"
        )

    cursor = int(account.ledger_seq or 0)
    if cursor != state.last_ledger_seq:
        differences.append(
            f"ledger_seq: materialized={cursor} replayed={state.last_ledger_seq}"
        )

    unlinked_settlements = (
        db.query(PaperCorporateActionEvent)
        .filter(
            PaperCorporateActionEvent.stage == "cash_settled",
            PaperCorporateActionEvent.cash_event_id.is_(None),
            PaperCorporateActionEvent.cash_amount > 0,
        )
        .count()
    )
    if unlinked_settlements:
        blockers.append(
            "corporate_cash_settled_without_cash_event:"
            f"{unlinked_settlements}"
        )

    return ReplayAudit(
        ok=not differences and not blockers,
        differences=tuple(differences),
        blockers=tuple(blockers),
    )
