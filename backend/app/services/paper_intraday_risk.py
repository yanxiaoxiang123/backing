"""Independent intraday paper risk engine (design 7 and 7.1).

The legacy daily ``portfolio-risk-v1`` engine keeps its original meaning.  This
module owns the separate ``portfolio-risk-intraday-v1`` engine:

* it evaluates one exact :class:`OrderIntent` against live execution facts and
  the saved account-wide stop assumptions;
* it never sizes a manual quantity (manual orders keep their shares/limit);
* agent proposals are sized from a target weight into whole lots at the stated
  limit price, conservatively including fees and the previous-session volume
  cap, and every suggestion is then re-checked by the same exact evaluator;
* a pure reduction may bypass missing stops and legacy concentration limits,
  but never the session, security rules, quote, T+1, fee or cash checks;
* receivables count toward equity but are not spendable and never satisfy the
  minimum cash reserve; pending bonus shares count toward exposure;
* saving a setting is handled by :mod:`paper.risk_settings`; this module never
  writes a stop implicitly.

No function here fetches a provider.  ``evaluate_intraday_risk`` is pure;
``assess_intraday_run_risk`` only writes one risk artifact through the existing
artifact store.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.agent_runtime.artifacts import emit_artifact, filename_of, read_artifact
from app.agent_runtime.paper.contracts import (
    AccountFacts,
    ExecutionFacts,
    FeeBreakdown,
    OrderIntent,
    QuoteEvidence,
    RiskDecision,
    RiskSettingsSnapshot,
    SecurityRules,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import (
    PaperEvidenceUnavailable,
    PaperIntradayRiskEvidenceInvalid,
    PaperOrderNotExecutable,
    PaperRiskSettingsChanged,
    PaperRiskSettingsMismatch,
)
from app.agent_runtime.paper.intraday_rules import (
    MAX_QUOTE_AGE_SECONDS,
    MIN_QUOTE_AGE_SECONDS,
    is_continuous_trading,
    quote_age_seconds,
    trading_date,
)
from app.agent_runtime.paper.ledger import read_account_facts
from app.agent_runtime.paper.money import ZERO, estimate_fees, money
from app.agent_runtime.paper.risk_settings import get_risk_settings
from app.agent_runtime.stores import create_stores
from app.config import settings as app_settings
from app.domain.paper import IntradayRunRiskRequest, IntradayRunRiskView
from app.domain.risk import RiskLimits
from app.models.agent_runtime import AgentRun, ArtifactRecord
from app.services.market_data import digest

ENGINE_VERSION = "portfolio-risk-intraday-v1"
DAILY_ENGINE_VERSION = "portfolio-risk-v1"
POLICY_VERSION = "paper-policy-v1"
RISK_ARTIFACT_TYPE = "portfolio_risk_assessment"
RISK_ARTIFACT_MAX_AGE_SECONDS = 300
LOT_SIZE = 100

#: A buy may only be shrunk for limits that improve with fewer shares.  Evidence
#: or identity failures cannot be fixed by trading less.
_SHRINKABLE_BUY_REASONS = frozenset(
    {
        "insufficient_cash",
        "minimum_cash_limit",
        "single_position_limit",
        "gross_exposure_limit",
        "position_stop_risk_limit",
        "portfolio_stop_risk_limit",
        "participation_exceeded",
    }
)

__all__ = [
    "DAILY_ENGINE_VERSION",
    "ENGINE_VERSION",
    "POLICY_VERSION",
    "RISK_ARTIFACT_MAX_AGE_SECONDS",
    "RISK_ARTIFACT_TYPE",
    "assess_intraday_run_risk",
    "evaluate_intraday_risk",
    "validate_intraday_risk_artifact",
]


# ---------------------------------------------------------------------------
# decimal limit helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _LimitRatios:
    max_single_weight: Decimal
    max_gross_weight: Decimal
    minimum_cash_weight: Decimal
    max_position_loss: Decimal
    max_portfolio_loss: Decimal
    max_participation: Decimal
    max_sector_weight: Decimal | None = None


def _ratio(value: Decimal | float | int | str | None) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError("risk limit ratios must not be booleans")
    # Legacy RiskLimits stores floats.  It enters intraday arithmetic only
    # through its decimal text so no binary artefact reaches a comparison.
    return money(str(value) if isinstance(value, float) else value)


def _bounded_limits(limits: RiskLimits) -> _LimitRatios:
    if not isinstance(limits, RiskLimits):
        raise TypeError("limits must be a RiskLimits instance")
    bounded = limits.bounded_by(app_settings.PAPER_RISK_LIMITS)
    return _bounded_ratios(
        max_single_weight=bounded.max_single_weight,
        max_gross_weight=bounded.max_gross_weight,
        minimum_cash_weight=bounded.minimum_cash_weight,
        max_position_loss=bounded.max_position_loss,
        max_portfolio_loss=bounded.max_portfolio_loss,
        max_participation=bounded.max_participation,
        max_sector_weight=bounded.max_sector_weight,
    )


def _bounded_request_limits(limits) -> _LimitRatios:
    """Bound the Decimal intraday request by the same server policy."""
    return _bounded_ratios(
        max_single_weight=limits.max_single_weight,
        max_gross_weight=limits.max_gross_weight,
        minimum_cash_weight=limits.minimum_cash_weight,
        max_position_loss=limits.max_position_loss,
        max_portfolio_loss=limits.max_portfolio_loss,
        max_participation=limits.max_participation,
        max_sector_weight=limits.max_sector_weight,
    )


def _bounded_ratios(
    *,
    max_single_weight,
    max_gross_weight,
    minimum_cash_weight,
    max_position_loss,
    max_portfolio_loss,
    max_participation,
    max_sector_weight,
) -> _LimitRatios:
    policy = app_settings.PAPER_RISK_LIMITS
    policy_single = _ratio(policy.max_single_weight)
    policy_gross = _ratio(policy.max_gross_weight)
    policy_cash = _ratio(policy.minimum_cash_weight)
    policy_position = _ratio(policy.max_position_loss)
    policy_portfolio = _ratio(policy.max_portfolio_loss)
    policy_participation = _ratio(policy.max_participation)
    policy_sector = _ratio(policy.max_sector_weight)

    def capped(value, ceiling: Decimal) -> Decimal:
        candidate = _ratio(value)
        return min(candidate, ceiling)

    sector = _ratio(max_sector_weight)
    if policy_sector is not None:
        sector = policy_sector if sector is None else min(sector, policy_sector)
    return _LimitRatios(
        max_single_weight=capped(max_single_weight, policy_single),
        max_gross_weight=capped(max_gross_weight, policy_gross),
        # A minimum cash buffer may only be tightened by the client, never
        # relaxed below the server policy.
        minimum_cash_weight=max(_ratio(minimum_cash_weight), policy_cash),
        max_position_loss=capped(max_position_loss, policy_position),
        max_portfolio_loss=capped(max_portfolio_loss, policy_portfolio),
        max_participation=capped(max_participation, policy_participation),
        max_sector_weight=sector,
    )


def _limits_payload(ratios: _LimitRatios) -> dict[str, str | None]:
    return {
        "max_single_weight": format(ratios.max_single_weight, "f"),
        "max_gross_weight": format(ratios.max_gross_weight, "f"),
        "minimum_cash_weight": format(ratios.minimum_cash_weight, "f"),
        "max_position_loss": format(ratios.max_position_loss, "f"),
        "max_portfolio_loss": format(ratios.max_portfolio_loss, "f"),
        "max_participation": format(ratios.max_participation, "f"),
        "max_sector_weight": (
            format(ratios.max_sector_weight, "f")
            if ratios.max_sector_weight is not None
            else None
        ),
    }


def _limit_risk_limits(ratios: _LimitRatios) -> RiskLimits:
    """Round-trip the bounded decimals through the legacy RiskLimits contract."""
    return RiskLimits(
        max_single_weight=float(ratios.max_single_weight),
        max_gross_weight=float(ratios.max_gross_weight),
        minimum_cash_weight=float(ratios.minimum_cash_weight),
        max_position_loss=float(ratios.max_position_loss),
        max_portfolio_loss=float(ratios.max_portfolio_loss),
        max_participation=float(ratios.max_participation),
        max_sector_weight=(
            float(ratios.max_sector_weight)
            if ratios.max_sector_weight is not None
            else None
        ),
    )


# ---------------------------------------------------------------------------
# pure evaluation helpers
# ---------------------------------------------------------------------------


def _require_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _on_tick(price: Decimal, tick: Decimal) -> bool:
    if not isinstance(price, Decimal) or not isinstance(tick, Decimal):
        return False
    if not price.is_finite() or not tick.is_finite() or tick <= 0:
        return False
    try:
        return price % tick == 0
    except InvalidOperation:  # pragma: no cover - defensive
        return False


def _quote_reason(
    quote: QuoteEvidence | None, stock_code: str, observed: datetime
) -> str | None:
    if quote is None:
        return "quote_missing"
    if quote.stock_code != stock_code:
        return "quote_stock_mismatch"
    if quote.status != "ok" or quote.stale:
        return "quote_not_fresh"
    try:
        if not is_continuous_trading(quote.market_at):
            return "quote_outside_trading_session"
        if trading_date(quote.market_at) != trading_date(observed):
            return "quote_market_date_mismatch"
        age = quote_age_seconds(observed, quote.market_at)
    except (TypeError, ValueError):
        return "quote_market_time_invalid"
    if not (MIN_QUOTE_AGE_SECONDS <= age <= MAX_QUOTE_AGE_SECONDS):
        return "quote_age_out_of_bounds"
    return None


def _rules_reason(
    rules: SecurityRules | None, stock_code: str, observed: datetime
) -> str | None:
    if rules is None:
        return "rules_missing"
    if not rules.verified:
        return "rules_unverified"
    if rules.stock_code != stock_code:
        return "rules_stock_mismatch"
    if rules.trade_date != trading_date(observed):
        return "rules_trade_date_mismatch"
    if rules.board != "main_board" or not rules.ordinary_equity:
        return "security_not_eligible"
    if rules.suspended:
        return "security_suspended"
    return None


def _quantities(account: AccountFacts, stock_code: str) -> tuple[int, int, int]:
    holding = account.listed_positions.get(stock_code)
    listed = int(holding.listed_quantity) if holding is not None else 0
    if holding is not None:
        pending = int(holding.pending_quantity)
    else:
        pending = int(account.pending_positions.get(stock_code, 0))
    return max(0, listed), max(0, pending), max(0, listed) + max(0, pending)


def _held_codes(account: AccountFacts) -> tuple[str, ...]:
    codes = set(account.listed_positions) | set(account.pending_positions)
    return tuple(
        code
        for code in sorted(codes)
        if _quantities(account, code)[2] > 0
    )


def _held_values(
    account: AccountFacts,
    facts: ExecutionFacts,
    observed: datetime,
) -> tuple[dict[str, Decimal] | None, str | None]:
    values: dict[str, Decimal] = {}
    for code in _held_codes(account):
        reason = _quote_reason(facts.quotes.get(code), code, observed)
        if reason is not None:
            return None, "market_coverage_missing"
        quote = facts.quotes[code]
        values[code] = money(quote.last_price * _quantities(account, code)[2])
    return values, None


def _participation_capacity(
    prior_volume: int | None, max_participation: Decimal
) -> int | None:
    if prior_volume is None:
        return None
    raw = Decimal(int(prior_volume)) * max_participation
    lots = int((raw / LOT_SIZE).to_integral_value(rounding=ROUND_FLOOR))
    return lots * LOT_SIZE


def _fingerprint(
    intent: OrderIntent,
    account: AccountFacts,
    facts: ExecutionFacts,
    snapshot: RiskSettingsSnapshot,
    limits: _LimitRatios,
    *,
    exclude_order_id: str | None,
    fill_price: Decimal | None,
) -> str:
    payload = {
        "intent": economic_fingerprint(intent),
        "account_revision": account.revision,
        "active_share_reservations": {
            order_id: {"stock_code": code, "shares": int(shares)}
            for order_id, (code, shares) in sorted(
                account.active_share_reservations.items()
            )
        },
        "settings_version": snapshot.version,
        "settings_stops": {
            code: format(value, "f") for code, value in sorted(snapshot.stops.items())
        },
        "limits": _limits_payload(limits),
        "exclude_order_id": exclude_order_id,
        "fill_price": format(fill_price, "f") if fill_price is not None else None,
        "quotes": {
            code: quote.fingerprint for code, quote in sorted(facts.quotes.items())
        },
        "rules": {
            code: {
                "calendar": rule.calendar_evidence_version,
                "status": rule.security_status_version,
                "trade_date": rule.trade_date.isoformat(),
                "verified": rule.verified,
            }
            for code, rule in sorted(facts.rules.items())
        },
        "prior_volumes": {
            code: int(volume) for code, volume in sorted(facts.prior_volumes.items())
        },
        "observed_at": facts.observed_at.isoformat() if facts.observed_at else None,
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _decision(
    allowed: bool,
    reason_code: str,
    *,
    snapshot: RiskSettingsSnapshot,
    account: AccountFacts,
    fingerprint: str,
    required_cash: Decimal = ZERO,
    required_shares: int = 0,
    fees: FeeBreakdown | None = None,
    stop_risk: Decimal = ZERO,
) -> RiskDecision:
    return RiskDecision(
        allowed=allowed,
        reason_code=reason_code,
        required_cash=money(required_cash),
        required_shares=int(required_shares),
        estimated_fees=fees,
        stop_risk=money(stop_risk),
        engine_version=ENGINE_VERSION,
        policy_version=POLICY_VERSION,
        settings_version=snapshot.version,
        account_revision=account.revision,
        input_fingerprint=fingerprint,
    )


# ---------------------------------------------------------------------------
# exact evaluator
# ---------------------------------------------------------------------------


def evaluate_intraday_risk(
    intent: OrderIntent,
    account: AccountFacts,
    facts: ExecutionFacts,
    settings: RiskSettingsSnapshot,
    limits: RiskLimits,
    *,
    exclude_order_id: str | None = None,
    fill_price: Decimal | None = None,
) -> RiskDecision:
    """Evaluate one exact manual/agent order inside the intraday engine.

    ``fill_price`` is the price that would actually settle a pre-fill check; the
    order's limit price is used when it is absent.  ``exclude_order_id`` drops
    the order's own cash freeze so a fill check never double-reserves it.
    """
    if not isinstance(intent, OrderIntent):
        raise TypeError("intent must be an OrderIntent")
    if not isinstance(account, AccountFacts):
        raise TypeError("account must be AccountFacts")
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")
    if not isinstance(settings, RiskSettingsSnapshot):
        raise TypeError("settings must be a RiskSettingsSnapshot")
    ratios = _bounded_limits(limits)
    fingerprint = _fingerprint(
        intent,
        account,
        facts,
        settings,
        ratios,
        exclude_order_id=exclude_order_id,
        fill_price=fill_price,
    )

    def fail(reason: str, *, fees: FeeBreakdown | None = None, **kwargs) -> RiskDecision:
        return _decision(
            False,
            reason,
            snapshot=settings,
            account=account,
            fingerprint=fingerprint,
            fees=fees,
            **kwargs,
        )

    if facts.account_revision != account.revision:
        return fail("stale_account_facts")
    observed = facts.observed_at
    if observed is None:
        return fail("evidence_time_missing")
    try:
        observed = _require_aware(observed, "facts.observed_at")
    except (TypeError, ValueError):
        return fail("evidence_time_invalid")
    if not is_continuous_trading(observed):
        return fail("outside_trading_session")

    code = intent.stock_code
    quote_reason = _quote_reason(facts.quotes.get(code), code, observed)
    if quote_reason is not None:
        return fail(quote_reason)
    rules_reason = _rules_reason(facts.rules.get(code), code, observed)
    if rules_reason is not None:
        return fail(rules_reason)
    rules = facts.rules[code]

    if not _on_tick(intent.limit_price, rules.tick_size):
        return fail("limit_price_not_tick")
    if intent.limit_price > rules.limit_up or intent.limit_price < rules.limit_down:
        return fail("limit_price_outside_band")

    execution_price = intent.limit_price
    if fill_price is not None:
        if (
            not isinstance(fill_price, Decimal)
            or not fill_price.is_finite()
            or fill_price <= 0
        ):
            return fail("fill_price_invalid")
        if not _on_tick(fill_price, rules.tick_size):
            return fail("fill_price_not_tick")
        if intent.side == "buy" and fill_price > intent.limit_price:
            return fail("fill_price_beyond_limit")
        if intent.side == "sell" and fill_price < intent.limit_price:
            return fail("fill_price_beyond_limit")
        execution_price = money(fill_price)

    listed, _pending, _economic = _quantities(account, code)
    fees = estimate_fees(intent.side, execution_price, intent.quantity)

    if intent.side == "buy":
        if intent.quantity % LOT_SIZE != 0:
            return fail("buy_lot_size", fees=fees, required_shares=intent.quantity)
    else:
        if intent.quantity > listed:
            return fail(
                "sell_exceeds_available", fees=fees, required_shares=intent.quantity
            )
        bought_today = int(account.bought_today.get(code, 0))
        if intent.quantity > max(0, listed - bought_today):
            return fail("t_plus_one", fees=fees, required_shares=intent.quantity)
        frozen_shares = sum(
            shares
            for order_id, (held_code, shares) in account.active_share_reservations.items()
            if held_code == code and order_id != exclude_order_id
        )
        available = max(0, listed - bought_today - frozen_shares)
        if intent.quantity > available:
            # A sell freeze held by another order is not the same hard rule as
            # T+1, but it is still a hard account-level block.
            return fail(
                "sell_shares_frozen", fees=fees, required_shares=intent.quantity
            )
        if intent.quantity % LOT_SIZE != 0 and intent.quantity != available:
            return fail(
                "odd_lot_requires_full_position",
                fees=fees,
                required_shares=intent.quantity,
            )

    capacity = _participation_capacity(
        facts.prior_volumes.get(code), ratios.max_participation
    )
    if capacity is None:
        return fail(
            "participation_evidence_missing",
            fees=fees,
            required_shares=intent.quantity,
        )
    if intent.quantity > capacity:
        return fail(
            "participation_exceeded", fees=fees, required_shares=intent.quantity
        )

    if intent.side == "sell":
        # A reduction never increases any security quantity.  Missing stops and
        # legacy concentration limits do not block it, but identity, session,
        # quote, rules, T+1, freezes and fee-after cash were already checked.
        proceeds = money(execution_price * intent.quantity)
        cash_after = money(account.cash + proceeds - fees.total)
        if cash_after < 0:
            return fail(
                "insufficient_cash", fees=fees, required_shares=intent.quantity
            )
        return _decision(
            True,
            "ok",
            snapshot=settings,
            account=account,
            fingerprint=fingerprint,
            required_shares=intent.quantity,
            fees=fees,
            stop_risk=ZERO,
        )

    if ratios.max_sector_weight is not None:
        # ExecutionFacts has no verified sector classification; enabling the
        # limit for an exposure-increasing order would be a silent bypass.
        # A reduction cannot increase sector exposure and stays allowed.
        return fail("sector_limit_unsupported", fees=fees, required_shares=intent.quantity)

    # A buy needs an explicit saved assumption for the target and every held
    # security (including pending-only bonus shares).
    target_stop = settings.stops.get(code)
    if target_stop is None:
        return fail("risk_settings_missing", fees=fees, required_shares=intent.quantity)
    values, coverage_reason = _held_values(account, facts, observed)
    if coverage_reason is not None:
        return fail(coverage_reason, fees=fees, required_shares=intent.quantity)
    for held_code in _held_codes(account):
        if settings.stops.get(held_code) is None:
            return fail(
                "risk_settings_missing", fees=fees, required_shares=intent.quantity
            )

    other_reserved = money(
        sum(
            (
                amount
                for order_id, amount in account.active_reservations.items()
                if order_id != exclude_order_id
            ),
            ZERO,
        )
    )
    available_cash = money(account.cash - other_reserved)
    required_cash = money(execution_price * intent.quantity + fees.total)
    if required_cash > available_cash:
        return fail(
            "insufficient_cash",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )

    cash_after = money(account.cash - required_cash)
    quantities = {held: _quantities(account, held)[2] for held in _held_codes(account)}
    quantities[code] = quantities.get(code, 0) + intent.quantity
    post_values: dict[str, Decimal] = {}
    for held_code, quantity in quantities.items():
        if quantity <= 0:
            continue
        held_quote = facts.quotes.get(held_code)
        if held_quote is None:
            return fail(
                "market_coverage_missing",
                fees=fees,
                required_cash=required_cash,
                required_shares=intent.quantity,
            )
        post_values[held_code] = money(held_quote.last_price * quantity)

    equity_after = money(
        cash_after + account.receivable + sum(post_values.values(), ZERO)
    )
    if equity_after <= 0:
        return fail(
            "non_positive_equity",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )

    free_cash_after = money(cash_after - other_reserved)
    if free_cash_after < 0:
        return fail(
            "insufficient_cash",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )
    if free_cash_after < ratios.minimum_cash_weight * equity_after:
        return fail(
            "minimum_cash_limit",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )

    target_value = post_values.get(code, ZERO)
    if target_value > ratios.max_single_weight * equity_after:
        return fail(
            "single_position_limit",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )
    gross_value = sum(post_values.values(), ZERO)
    if gross_value > ratios.max_gross_weight * equity_after:
        return fail(
            "gross_exposure_limit",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )

    raw_stop_risk = ZERO
    for held_code in sorted(post_values):
        stop = settings.stops.get(held_code)
        if stop is None:
            return fail(
                "risk_settings_missing",
                fees=fees,
                required_cash=required_cash,
                required_shares=intent.quantity,
            )
        position_risk = post_values[held_code] * stop / equity_after
        if position_risk > ratios.max_position_loss:
            return fail(
                "position_stop_risk_limit",
                fees=fees,
                required_cash=required_cash,
                required_shares=intent.quantity,
            )
        raw_stop_risk += position_risk
    if raw_stop_risk > ratios.max_portfolio_loss:
        return fail(
            "portfolio_stop_risk_limit",
            fees=fees,
            required_cash=required_cash,
            required_shares=intent.quantity,
        )

    return _decision(
        True,
        "ok",
        snapshot=settings,
        account=account,
        fingerprint=fingerprint,
        required_cash=required_cash,
        required_shares=intent.quantity,
        fees=fees,
        stop_risk=money(raw_stop_risk),
    )


# ---------------------------------------------------------------------------
# agent run risk assessment
# ---------------------------------------------------------------------------


def _ensure_run(db: Session, run_id: str) -> None:
    if db.query(AgentRun.id).filter(AgentRun.run_id == run_id).first() is None:
        raise PaperOrderNotExecutable("Risk assessment run not found")


def _quote_evidence_payload(quote: QuoteEvidence | None) -> dict | None:
    if quote is None:
        return None
    return {
        "stock_code": quote.stock_code,
        "last_price": format(quote.last_price, "f"),
        "previous_close": format(quote.previous_close, "f"),
        "volume_shares": int(quote.volume_shares),
        "market_at": quote.market_at.isoformat(),
        "received_at": quote.received_at.isoformat(),
        "source_id": quote.source_id,
        "vendor": quote.vendor,
        "fingerprint": quote.fingerprint,
        "status": quote.status,
        "stale": quote.stale,
    }


def _rules_evidence_payload(rule: SecurityRules | None) -> dict | None:
    if rule is None:
        return None
    return {
        "stock_code": rule.stock_code,
        "trade_date": rule.trade_date.isoformat(),
        "board": rule.board,
        "ordinary_equity": rule.ordinary_equity,
        "suspended": rule.suspended,
        "tick_size": format(rule.tick_size, "f"),
        "limit_up": format(rule.limit_up, "f"),
        "limit_down": format(rule.limit_down, "f"),
        "calendar_evidence_version": rule.calendar_evidence_version,
        "security_status_version": rule.security_status_version,
        "verified": rule.verified,
    }


def _account_payload(account: AccountFacts) -> dict:
    return {
        "account_id": account.account_id,
        "revision": account.revision,
        "cash": format(account.cash, "f"),
        "initial_cash": format(account.initial_cash, "f"),
        "receivable": format(account.receivable, "f"),
        "listed": {
            code: int(holding.listed_quantity)
            for code, holding in sorted(account.listed_positions.items())
        },
        "pending": {
            code: int(quantity)
            for code, quantity in sorted(account.pending_positions.items())
        },
        "active_reservations": {
            order_id: format(amount, "f")
            for order_id, amount in sorted(account.active_reservations.items())
        },
        "active_share_reservations": {
            order_id: {"stock_code": code, "shares": int(shares)}
            for order_id, (code, shares) in sorted(
                account.active_share_reservations.items()
            )
        },
        "bought_today": {
            code: int(quantity) for code, quantity in sorted(account.bought_today.items())
        },
    }


def _settings_payload(snapshot: RiskSettingsSnapshot) -> dict:
    return {
        "version": snapshot.version,
        "stops": {
            code: format(value, "f") for code, value in sorted(snapshot.stops.items())
        },
    }


def assess_intraday_run_risk(
    db: Session,
    run_id: str,
    request: IntradayRunRiskRequest,
    *,
    facts: ExecutionFacts,
    now: datetime,
    persist: bool = True,
) -> IntradayRunRiskView:
    """Size an agent's target weights and (optionally) persist risk evidence.

    The saved settings version is read from the account, never accepted from
    the client.  A request that names a different saved stop raises
    ``risk_settings_mismatch``; a stale ``risk_settings_version`` raises
    ``risk_settings_changed``.  Every suggested order then goes through
    :func:`evaluate_intraday_risk` exactly like a manual order.

    ``persist=False`` returns an in-memory assessment (artifact id ``0``)
    without writing an artifact row or committing the caller's transaction;
    Task 6's approval re-check uses this.  ``persist=True`` is the default
    Task 8/outside-lock path and writes the artifact through the existing
    store (which commits).
    """
    if not isinstance(request, IntradayRunRiskRequest):
        raise TypeError("request must be an IntradayRunRiskRequest")
    if not isinstance(facts, ExecutionFacts):
        raise TypeError("facts must be ExecutionFacts")
    observed_now = _require_aware(now, "now")
    db.flush()
    _ensure_run(db, run_id)

    if facts.observed_at is None:
        raise PaperEvidenceUnavailable("execution facts are missing an observation time")
    facts_at = _require_aware(facts.observed_at, "facts.observed_at")
    age = (observed_now - facts_at).total_seconds()
    if age < 0 or age > RISK_ARTIFACT_MAX_AGE_SECONDS:
        raise PaperEvidenceUnavailable("execution facts are stale or from the future")

    snapshot = get_risk_settings(db)
    if request.risk_settings_version != snapshot.version:
        raise PaperRiskSettingsChanged(
            "risk settings changed since this request read their version"
        )
    account = read_account_facts(db, now=observed_now)
    if facts.account_revision != account.revision:
        raise PaperEvidenceUnavailable(
            "account facts changed while execution evidence was collected"
        )

    ratios = _bounded_request_limits(request.limits)
    effective_limits = _limit_risk_limits(ratios)
    observed = facts_at
    rejection_reasons: list[str] = []
    suggested: list[OrderIntent] = []
    order_payloads: list[dict] = []
    decisions: dict[str, dict] = {}

    values, coverage_reason = _held_values(account, facts, observed)
    equity: Decimal | None = None
    if values is not None:
        equity = money(
            account.cash + account.receivable + sum(values.values(), ZERO)
        )

    for target in request.targets:
        code = target.stock_code
        saved_stop = snapshot.stops.get(code)
        if target.stop_loss_pct is not None:
            if saved_stop is None or saved_stop != target.stop_loss_pct:
                raise PaperRiskSettingsMismatch(
                    f"saved stop for {code} does not match the requested stop"
                )
        quote_reason = _quote_reason(facts.quotes.get(code), code, observed)
        if quote_reason is not None:
            rejection_reasons.append(f"{quote_reason}:{code}")
            continue
        rules_reason = _rules_reason(facts.rules.get(code), code, observed)
        if rules_reason is not None:
            rejection_reasons.append(f"{rules_reason}:{code}")
            continue

        limit_price = request.limit_prices[code]
        if (
            not isinstance(limit_price, Decimal)
            or not limit_price.is_finite()
            or limit_price <= 0
        ):
            # The domain model rejects this at the API boundary; keep the
            # service deterministic for direct/in-memory callers instead of
            # dividing by zero or raising from OrderIntent.
            rejection_reasons.append(f"limit_price_invalid:{code}")
            continue
        listed, _pending, economic = _quantities(account, code)
        if target.target_weight > ratios.max_single_weight:
            # A legacy position already above the cap may still be reduced to a
            # target that is itself above the cap.  Only an increase/hold above
            # the cap is rejected; the exact sell evaluator has no
            # concentration check.
            current_weight = (
                money(facts.quotes[code].last_price * economic) / equity
                if equity is not None and equity > 0
                else Decimal("1")
            )
            if target.target_weight >= current_weight:
                rejection_reasons.append(f"target_weight_exceeds_limit:{code}")
                continue

        if target.target_weight == 0:
            desired = 0
        else:
            if equity is None:
                rejection_reasons.append(
                    f"{coverage_reason or 'market_coverage_missing'}:{code}"
                )
                continue
            if equity <= 0:
                rejection_reasons.append(f"non_positive_equity:{code}")
                continue
            raw = equity * target.target_weight / limit_price / LOT_SIZE
            desired = int(raw.to_integral_value(rounding=ROUND_FLOOR)) * LOT_SIZE

        if desired > economic:
            # The economic position may contain an odd lot (bonus shares or
            # pending shares).  Floor the *delta* to a whole lot before it
            # reaches OrderIntent/evaluator, so a 150-share holding targeting
            # 500 buys 300, not an invalid 350.
            delta = (desired - economic) // LOT_SIZE * LOT_SIZE
            if delta < LOT_SIZE:
                decisions[code] = {
                    "allowed": True,
                    "reason_code": "within_one_lot",
                    "required_cash": "0.0000",
                    "stop_risk": "0.0000",
                }
                continue
            capacity = _participation_capacity(
                facts.prior_volumes.get(code), ratios.max_participation
            )
            if capacity is None:
                rejection_reasons.append(f"participation_evidence_missing:{code}")
                continue
            delta = min(delta, capacity)
            if delta < LOT_SIZE:
                rejection_reasons.append(f"participation_exhausted:{code}")
                continue
            quantity = delta
            last_decision: RiskDecision | None = None
            while quantity >= LOT_SIZE:
                intent = OrderIntent(code, "buy", quantity, limit_price)
                decision = evaluate_intraday_risk(
                    intent, account, facts, snapshot, effective_limits
                )
                last_decision = decision
                if decision.allowed:
                    break
                if decision.reason_code not in _SHRINKABLE_BUY_REASONS:
                    break
                quantity -= LOT_SIZE
            if last_decision is None or not last_decision.allowed:
                reason = last_decision.reason_code if last_decision else "minimum_buy"
                rejection_reasons.append(f"{reason}:{code}")
                continue
            intent = OrderIntent(code, "buy", quantity, limit_price)
            suggested.append(intent)
            sizing_reasons = [
                "目标权重",
                "限价与费用保守整手",
                "账户可用现金",
                "单票止损预算",
                "前一交易日成交量容量",
            ]
            if quantity < desired - economic:
                # Covers both odd-lot flooring and the exact-risk shrink loop.
                sizing_reasons.append(
                    f"已按整手/风险容量缩减:{last_decision.reason_code}"
                )
            order_payloads.append(
                {
                    "stock_code": code,
                    "side": "buy",
                    "quantity": quantity,
                    "limit_price": format(limit_price, "f"),
                    "execution_mode": "intraday_snapshot",
                    "economic_fingerprint": economic_fingerprint(intent),
                    "sizing_reasons": sizing_reasons,
                    "desired_quantity": desired,
                    "equity": format(equity, "f") if equity is not None else None,
                }
            )
            decisions[code] = {
                "allowed": True,
                "reason_code": last_decision.reason_code,
                "required_cash": format(last_decision.required_cash, "f"),
                "stop_risk": format(last_decision.stop_risk, "f"),
            }
            continue

        if desired < economic:
            frozen_shares = sum(
                shares
                for held_code, shares in account.active_share_reservations.values()
                if held_code == code
            )
            available = max(
                0,
                listed - int(account.bought_today.get(code, 0)) - frozen_shares,
            )
            quantity = min(economic - desired, available)
            full_liquidation = desired == 0 and quantity == available and available > 0
            if not full_liquidation:
                quantity = quantity // LOT_SIZE * LOT_SIZE
            if quantity <= 0:
                rejection_reasons.append(f"no_sellable_shares:{code}")
                continue
            capacity = _participation_capacity(
                facts.prior_volumes.get(code), ratios.max_participation
            )
            if capacity is None:
                rejection_reasons.append(f"participation_evidence_missing:{code}")
                continue
            if quantity > capacity:
                quantity = capacity // LOT_SIZE * LOT_SIZE
                full_liquidation = False
            if quantity <= 0:
                rejection_reasons.append(f"participation_exhausted:{code}")
                continue
            intent = OrderIntent(code, "sell", quantity, limit_price)
            decision = evaluate_intraday_risk(
                intent, account, facts, snapshot, effective_limits
            )
            if not decision.allowed:
                rejection_reasons.append(f"{decision.reason_code}:{code}")
                continue
            suggested.append(intent)
            order_payloads.append(
                {
                    "stock_code": code,
                    "side": "sell",
                    "quantity": quantity,
                    "limit_price": format(limit_price, "f"),
                    "execution_mode": "intraday_snapshot",
                    "economic_fingerprint": economic_fingerprint(intent),
                    "sizing_reasons": [
                        "目标仓位差额",
                        "T+1 可用股份",
                        "前一交易日成交量容量",
                        "费用后现金非负",
                    ],
                    "desired_quantity": desired,
                    "equity": format(equity, "f") if equity is not None else None,
                }
            )
            decisions[code] = {
                "allowed": True,
                "reason_code": decision.reason_code,
                "required_cash": format(decision.required_cash, "f"),
                "stop_risk": format(decision.stop_risk, "f"),
            }
            continue

        # The target is already satisfied; this is not a rejection.
        decisions[code] = {
            "allowed": True,
            "reason_code": "no_order_needed",
            "required_cash": "0.0000",
            "stop_risk": "0.0000",
        }

    evidence = {
        "submitted_request": request.model_dump(mode="json"),
        "server_policy": app_settings.PAPER_RISK_LIMITS.model_dump(mode="json"),
        "effective_limits": _limits_payload(ratios),
        "settings": _settings_payload(snapshot),
        "account": _account_payload(account),
        "facts": {
            "observed_at": facts_at.isoformat(),
            "account_revision": int(facts.account_revision),
            "quotes": {
                code: _quote_evidence_payload(quote)
                for code, quote in sorted(facts.quotes.items())
            },
            "rules": {
                code: _rules_evidence_payload(rule)
                for code, rule in sorted(facts.rules.items())
            },
            "prior_volumes": {
                code: int(volume)
                for code, volume in sorted(facts.prior_volumes.items())
            },
        },
        "decisions": decisions,
    }
    payload = {
        "engine_version": ENGINE_VERSION,
        "policy_version": POLICY_VERSION,
        "run_id": run_id,
        "execution_mode": "intraday_snapshot",
        "as_of": observed_now.isoformat(),
        "account_id": account.account_id,
        "account_revision": account.revision,
        "risk_settings_version": snapshot.version,
        "rejected": bool(rejection_reasons),
        "rejection_reasons": rejection_reasons,
        "orders": order_payloads,
        "equity": format(equity, "f") if equity is not None else None,
        "evidence": evidence,
        "evidence_sha256": digest(evidence),
    }
    artifact_id = 0
    if persist:
        artifact = emit_artifact(
            create_stores(db),
            run_id,
            RISK_ARTIFACT_TYPE,
            f"risk-intraday-{payload['evidence_sha256']}.json",
            payload,
        )
        if artifact is None:
            raise PaperOrderNotExecutable("Unable to persist risk evidence")
        artifact_id = int(artifact["id"])
    return IntradayRunRiskView(
        risk_artifact_id=artifact_id,
        engine_version=ENGINE_VERSION,
        account_revision=account.revision,
        risk_settings_version=snapshot.version,
        rejected=bool(rejection_reasons),
        rejection_reasons=rejection_reasons,
        orders=suggested,
        created_at=observed_now,
    )


# ---------------------------------------------------------------------------
# artifact validation (shared by Tasks 6/7)
# ---------------------------------------------------------------------------


def _load_risk_artifact(
    db: Session, *, run_id: str, risk_artifact_id: int
) -> dict:
    artifact = db.get(ArtifactRecord, risk_artifact_id)
    if (
        artifact is None
        or artifact.run_id != run_id
        or artifact.artifact_type != RISK_ARTIFACT_TYPE
    ):
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact does not belong to the current run"
        )
    content = read_artifact(run_id, filename_of(artifact.uri))
    if (
        content is None
        or hashlib.sha256(content.encode("utf-8")).hexdigest() != artifact.checksum
    ):
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact file is missing or its checksum failed"
        )
    try:
        saved = json.loads(content)
    except (TypeError, ValueError) as exc:
        raise PaperIntradayRiskEvidenceInvalid("risk artifact is not valid JSON") from exc
    if not isinstance(saved, dict):
        raise PaperIntradayRiskEvidenceInvalid("risk artifact payload is not an object")
    return saved


def validate_intraday_risk_artifact(
    db: Session,
    *,
    run_id: str,
    risk_artifact_id: int,
    intent: OrderIntent,
    now: datetime,
    max_age_seconds: int = RISK_ARTIFACT_MAX_AGE_SECONDS,
    enforce_age: bool = True,
) -> dict:
    """Validate an intraday artifact before a proposal/approval/fill.

    The daily ``portfolio-risk-v1`` engine is rejected even when its hash is
    valid; it never authorizes an intraday order.  The artifact must belong to
    the run, carry the independent engine version, hash correctly, bind the
    current account-wide settings version and cover this exact economic
    intent.

    ``enforce_age=False`` is used at approval time: an order is valid for the
    whole trading day, and the approval re-evaluates current quotes/risk from
    freshly collected facts.  Age alone therefore must not reject it.
    """
    if not isinstance(intent, OrderIntent):
        raise TypeError("intent must be an OrderIntent")
    observed_now = _require_aware(now, "now")
    saved = _load_risk_artifact(
        db, run_id=run_id, risk_artifact_id=risk_artifact_id
    )
    engine = saved.get("engine_version")
    if engine != ENGINE_VERSION:
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact engine must be "
            f"{ENGINE_VERSION!r}; {DAILY_ENGINE_VERSION!r} cannot authorize "
            "intraday orders"
        )
    if saved.get("run_id") != run_id:
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact run does not match the current run"
        )
    if saved.get("execution_mode") != "intraday_snapshot":
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact is not an intraday_snapshot assessment"
        )
    if saved.get("rejected"):
        raise PaperIntradayRiskEvidenceInvalid("risk artifact rejected the proposal")
    if digest(saved.get("evidence")) != saved.get("evidence_sha256"):
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact evidence fingerprint is invalid"
        )
    as_of_raw = saved.get("as_of")
    try:
        as_of = _require_aware(
            datetime.fromisoformat(str(as_of_raw)), "risk artifact as_of"
        )
    except (TypeError, ValueError) as exc:
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact has no valid assessment timestamp"
        ) from exc
    age = (observed_now - as_of).total_seconds()
    if age < 0:
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact is from the future"
        )
    if enforce_age and age > max_age_seconds:
        raise PaperIntradayRiskEvidenceInvalid("risk artifact is stale")

    snapshot = get_risk_settings(db)
    if saved.get("risk_settings_version") != snapshot.version:
        raise PaperRiskSettingsChanged(
            "risk artifact was bound to an older risk settings version"
        )

    expected = economic_fingerprint(intent)
    covered = {
        row.get("economic_fingerprint")
        for row in saved.get("orders", [])
        if isinstance(row, dict)
    }
    if expected not in covered:
        raise PaperIntradayRiskEvidenceInvalid(
            "risk artifact does not cover this exact order intent"
        )
    return saved
