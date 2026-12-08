"""Account-wide performance from verified Shanghai close observations."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from statistics import covariance, variance
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.agent_runtime.paper.account import DEFAULT_ACCOUNT_ID
from app.agent_runtime.paper.money import money
from app.agent_runtime.paper.valuation import SHANGHAI, date_bounds
from app.models.paper_trading import PaperEquitySnapshot, PaperFill

BENCHMARK = "sh.000300"


def close_equity(
    db: Session, start: date, end: date, *, now: datetime
) -> dict[date, Decimal | None]:
    rows = (
        db.query(
            PaperEquitySnapshot.observed_at,
            PaperEquitySnapshot.total_equity,
            PaperEquitySnapshot.complete,
        )
        .filter(
            PaperEquitySnapshot.account_id == DEFAULT_ACCOUNT_ID,
            PaperEquitySnapshot.kind == "daily_close",
            PaperEquitySnapshot.observed_at >= date_bounds(start)[0],
            PaperEquitySnapshot.observed_at < date_bounds(end)[1],
            PaperEquitySnapshot.observed_at
            <= now.astimezone(timezone.utc).replace(tzinfo=None),
        )
        .order_by(PaperEquitySnapshot.observed_at, PaperEquitySnapshot.id)
    )
    # A complete close can supersede an earlier incomplete attempt. A later
    # failed retry does not erase the last verified close for that session.
    closes: dict[date, Decimal | None] = {}
    for observed_at, equity, complete in rows:
        day = observed_at.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).date()
        if complete and equity is not None:
            closes[day] = equity
        else:
            closes.setdefault(day, None)
    return closes


def max_drawdown(values: list[Decimal]) -> float | None:
    if len(values) < 2 or values[0] <= 0:
        return None
    peak = values[0]
    loss = Decimal(0)
    for value in values[1:]:
        peak = max(peak, value)
        loss = max(loss, (peak - value) / peak)
    return float(loss)


def _benchmark_closes(start: date, end: date) -> dict[date, Decimal]:
    from app.services.research_data import fetch_index_kline

    try:
        rows = fetch_index_kline(BENCHMARK, start.isoformat(), end.isoformat())[
            "payload"
        ]["kline"]
    except (ValueError, KeyError, TypeError):
        return {}
    closes = {}
    for row in rows:
        try:
            day = date.fromisoformat(str(row["date"]))
            price = Decimal(str(row["close"]))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if start <= day <= end and price.is_finite() and price > 0:
            closes[day] = price
    return closes


def _rate(value: Decimal, base: Decimal) -> float:
    return float(value / base - 1)


def account_performance(
    db: Session, start: date, end: date, *, now: datetime
) -> dict[str, Any]:
    equity = close_equity(db, start, end, now=now)
    available = {day: value for day, value in equity.items() if value is not None}
    values = list(available.values())
    result: dict[str, Any] = {
        "start_date": None,
        "end_date": None,
        "benchmark_code": BENCHMARK,
        "portfolio_return": None,
        "benchmark_return": None,
        "excess_return": None,
        "max_drawdown": max_drawdown(values),
        "beta": None,
        "exposure_effect": None,
        "residual_effect": None,
        "fees": None,
        "close_count": len(values),
        "missing_close_count": 0,
        "points": [],
    }
    if len(values) < 2 or values[0] <= 0:
        return result

    first_day, last_day = next(iter(available)), next(reversed(available))
    benchmark = _benchmark_closes(first_day, last_day)
    benchmark_base = benchmark.get(first_day)
    portfolio_return = _rate(values[-1], values[0])
    benchmark_return = (
        _rate(benchmark[last_day], benchmark_base)
        if benchmark_base is not None and last_day in benchmark
        else None
    )
    days = sorted(
        day for day in equity.keys() | benchmark.keys() if first_day <= day <= last_day
    )
    # As-of the two Shanghai closes: exclude fills already reflected in the opening point.
    fees = (
        db.query(
            func.sum(
                PaperFill.commission + PaperFill.stamp_tax + PaperFill.transfer_fee
            )
        )
        .filter(
            PaperFill.trade_date > first_day.isoformat(),
            PaperFill.trade_date <= last_day.isoformat(),
        )
        .scalar()
    )
    result.update(
        start_date=first_day,
        end_date=last_day,
        portfolio_return=portfolio_return,
        benchmark_return=benchmark_return,
        excess_return=portfolio_return - benchmark_return
        if benchmark_return is not None
        else None,
        fees=format(money(fees or 0), "f"),
        missing_close_count=sum(equity.get(day) is None for day in days),
        points=[
            {
                "date": day,
                "portfolio_return": _rate(available[day], values[0])
                if day in available
                else None,
                "benchmark_return": (
                    _rate(benchmark[day], benchmark_base)
                    if benchmark_base is not None and day in benchmark
                    else None
                ),
            }
            for day in days
        ],
    )
    # Use only adjacent chart dates with both series observed at both endpoints.
    if benchmark_return is not None:
        pairs = [
            (left, right)
            for left, right in pairwise(days)
            if left in available
            and available[left] > 0
            and right in available
            and left in benchmark
            and right in benchmark
        ]
        portfolio_changes = [
            _rate(available[right], available[left]) for left, right in pairs
        ]
        index_changes = [
            _rate(benchmark[right], benchmark[left]) for left, right in pairs
        ]
        if (
            len(index_changes) >= 2
            and (index_variance := variance(index_changes)) > 1e-12
        ):
            beta = covariance(portfolio_changes, index_changes) / index_variance
            exposure = beta * benchmark_return
            result.update(
                beta=beta,
                exposure_effect=exposure,
                residual_effect=portfolio_return - exposure,
            )
    return result
