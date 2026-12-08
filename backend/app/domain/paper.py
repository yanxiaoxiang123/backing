"""Strict API contracts for the intraday paper-trading workspace.

Financial values are Decimal internally and serialise as fixed four-decimal
strings. Binary floats are rejected at the boundary. Request/view field names
and meanings are fixed by the shared interface dictionary; later tasks reuse
these models instead of introducing synonymous dicts.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from app.agent_runtime.paper.contracts import OrderIntent
from app.agent_runtime.paper.money import money
from app.domain.stock_codes import normalize_stock_code

ExecutionMode = Literal["daily_open", "intraday_snapshot"]
OrderSource = Literal["agent", "manual"]


def _decimal_money(value: Any) -> Decimal:
    try:
        return money(value)
    except TypeError as exc:
        # Pydantic converts ValueError/AssertionError into a validation error;
        # a raw TypeError would escape as an HTTP 500 instead of a 422.
        raise ValueError(str(exc)) from exc


def _decimal_ratio(value: Any) -> Decimal:
    try:
        return money(value)
    except TypeError as exc:
        raise ValueError(str(exc)) from exc


Money = Annotated[
    Decimal,
    BeforeValidator(_decimal_money),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]
PositiveMoney = Annotated[
    Decimal,
    BeforeValidator(_decimal_money),
    Field(gt=0),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]
Ratio = Annotated[
    Decimal,
    BeforeValidator(_decimal_ratio),
    PlainSerializer(lambda value: format(value, "f"), return_type=str, when_used="json"),
]


class PaperModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PaperBuyQuote(PaperModel):
    """Read-only order-form reference; expiry is not execution authorization."""

    stock_code: str
    stock_name: str | None = None
    last_price: PositiveMoney | None = None
    change_percent: Ratio | None = None
    market_at: datetime | None = None
    usable_until: datetime | None = None
    reason: str | None = None


class IntradayRiskTarget(PaperModel):
    stock_code: str = Field(min_length=1)
    target_weight: Ratio = Field(ge=0, le=1)
    stop_loss_pct: Ratio | None = Field(default=None, gt=0, le=1)
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def normalise_code(self):
        self.stock_code = normalize_stock_code(self.stock_code)
        return self


class IntradayRiskLimits(PaperModel):
    """Decimal mirror of the server's RiskLimits; the server policy still caps it."""

    max_single_weight: Ratio = Field(default=Decimal("0.1500"), gt=0, le=1)
    max_gross_weight: Ratio = Field(default=Decimal("0.8000"), gt=0, le=1)
    minimum_cash_weight: Ratio = Field(default=Decimal("0.1000"), ge=0, lt=1)
    max_position_loss: Ratio = Field(default=Decimal("0.0100"), gt=0, le=1)
    max_portfolio_loss: Ratio = Field(default=Decimal("0.0500"), gt=0, le=1)
    max_participation: Ratio = Field(default=Decimal("0.0500"), gt=0, le=1)
    max_sector_weight: Ratio | None = Field(default=None, gt=0, le=1)


class IntradayRunRiskRequest(PaperModel):
    execution_mode: Literal["intraday_snapshot"] = "intraday_snapshot"
    targets: list[IntradayRiskTarget] = Field(min_length=1, max_length=100)
    limits: IntradayRiskLimits = Field(default_factory=IntradayRiskLimits)
    limit_prices: dict[str, PositiveMoney] = Field(min_length=1)
    risk_settings_version: int = Field(ge=0)

    @model_validator(mode="after")
    def consistent_targets_and_prices(self):
        if len({target.stock_code for target in self.targets}) != len(self.targets):
            raise ValueError("Each security must have exactly one target")
        normalised: dict[str, Decimal] = {}
        for code, price in self.limit_prices.items():
            normalised[normalize_stock_code(code)] = price
        self.limit_prices = normalised
        wanted = {target.stock_code for target in self.targets}
        if set(normalised) != wanted:
            missing = sorted(wanted - set(normalised))
            extra = sorted(set(normalised) - wanted)
            raise ValueError(
                f"limit_prices must cover exactly the targets (missing={missing}, extra={extra})"
            )
        if sum(target.target_weight for target in self.targets) > 1:
            raise ValueError("Target weights exceed one")
        return self


class IntradayRunRiskView(PaperModel):
    risk_artifact_id: int
    engine_version: str
    account_revision: int = Field(ge=0)
    risk_settings_version: int = Field(ge=0)
    rejected: bool
    rejection_reasons: list[str] = Field(default_factory=list)
    orders: list[OrderIntent] = Field(default_factory=list)
    created_at: datetime | None = None


class PaperControlView(PaperModel):
    execution_mode: ExecutionMode
    paused: bool
    revision: int = Field(ge=0)
    blockers: list[str] = Field(default_factory=list)


class OrderIntentRequest(PaperModel):
    """Manual order parameters; the authenticated actor is never a field."""

    stock_code: str = Field(min_length=1)
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0)
    limit_price: PositiveMoney
    execution_mode: Literal["intraday_snapshot"] = "intraday_snapshot"

    @model_validator(mode="after")
    def normalise_code(self):
        self.stock_code = normalize_stock_code(self.stock_code)
        return self

    def to_intent(self) -> OrderIntent:
        return OrderIntent(
            self.stock_code, self.side, self.quantity, self.limit_price
        )


class ConfirmOrderRequest(PaperModel):
    intent: OrderIntentRequest
    preview_id: str = Field(min_length=1)


class SaveRiskSettingRequest(PaperModel):
    stock_code: str = Field(min_length=1)
    stop_loss_pct: Ratio = Field(gt=0, le=1)
    expected_version: int = Field(ge=0)

    @model_validator(mode="after")
    def normalise_code(self):
        self.stock_code = normalize_stock_code(self.stock_code)
        return self


class RiskSettingsView(PaperModel):
    version: int = Field(ge=0)
    stops: dict[str, Money] = Field(default_factory=dict)


class PreviewView(PaperModel):
    preview_id: str
    expires_at: datetime
    economic_fingerprint: str
    account_revision: int = Field(ge=0)
    risk_settings_version: int = Field(ge=0)
    risk: dict[str, Any] = Field(default_factory=dict)


class OrderView(PaperModel):
    order_id: str
    source: OrderSource
    execution_mode: ExecutionMode
    status: str
    stock_code: str
    side: Literal["buy", "sell"]
    quantity: int = Field(gt=0)
    limit_price: Money | None = None
    valid_until: datetime | None = None
    economic_fingerprint: str | None = None
    authorization_id: int | None = None
    risk_check_id: int | None = None
    quote_evidence_id: int | None = None
    run_id: str | None = None
    approval_id: int | None = None
    risk_artifact_id: int | None = None
    target_trade_date: str | None = None
    trigger_note: str | None = None
    created_at: datetime | None = None
    activated_at: datetime | None = None
    expires_at: datetime | None = None


class CycleSummary(PaperModel):
    processed: int = 0
    filled: int = 0
    expired: int = 0
    skipped: int = 0
    reasons: dict[str, int] = Field(default_factory=dict)


class EngineHealth(PaperModel):
    leader: bool
    last_received_at: datetime | None = None
    last_success_at: datetime | None = None
    market_times: dict[str, datetime] = Field(default_factory=dict)
    anomalies: list[str] = Field(default_factory=list)
    recovery_required: bool = False
    accounting_blockers: list[str] = Field(default_factory=list)
    skipped: dict[str, int] = Field(default_factory=dict)
    skip_reasons: list[str] = Field(default_factory=list)


class PaperPositionView(PaperModel):
    """One holding projected with explicit economic, sellable and cost facts."""

    stock_code: str
    listed_quantity: int = Field(ge=0)
    pending_quantity: int = Field(ge=0)
    economic_quantity: int = Field(ge=0)
    sellable_quantity: int = Field(ge=0)
    reserved_quantity: int = Field(ge=0)
    total_cost: Money
    avg_cost: Money
    market_value: Money | None = None
    valuation_price: Money | None = None
    valuation_at: datetime | None = None
    gross_unrealized_pnl: Money | None = None
    missing_price_reason: str | None = None
    stop_loss_pct: Ratio | None = None
    stock_name: str | None = None
    unrealized_return: Ratio | None = None
    equity_weight: Ratio | None = None


class EquityPointView(PaperModel):
    observed_at: datetime
    kind: Literal["intraday", "daily_close"]
    #: ``None`` for an incomplete observation: a partial sum (known cash plus
    #: only the priced holdings) must never be presented as account equity.
    total_equity: Money | None = None
    complete: bool
    valuation_source: str
    missing_reason: str | None = None
    cash: Money = Decimal("0.0000")
    receivable: Money = Decimal("0.0000")
    market_value: Money | None = None
    valuation_at: datetime | None = None
    daily_pnl: Money | None = None
    daily_return: Ratio | None = None
    daily_return_reason: str | None = None


class PaperSummaryView(PaperModel):
    """Complete account projection; nullable returns mean "not available".

    A missing price never becomes a zero valuation: ``market_value``,
    ``total_equity``, ``net_pnl`` and ``position_pnl`` stay ``None`` while
    ``last_complete_equity``/``last_complete_at`` retain the last verified
    observation.  Daily returns are ``None`` with a stable reason whenever the
    previous complete close benchmark is absent or the current point is
    incomplete.
    """

    account_id: str
    execution_mode: ExecutionMode
    paused: bool
    blockers: list[str] = Field(default_factory=list)
    settings_version: int = Field(ge=0)
    matching_model: str
    tax_disclosure: str
    engine: EngineHealth
    cash: Money
    available_cash: Money
    reserved_cash: Money
    initial_cash: Money
    receivable: Money = Decimal("0.0000")
    market_value: Money | None = None
    total_equity: Money | None = None
    net_pnl: Money | None = None
    position_pnl: Money | None = None
    cumulative_fees: Money
    dividend_income: Money
    positions: list[PaperPositionView] = Field(default_factory=list)
    complete: bool
    valuation_at: datetime | None = None
    missing_reason: str | None = None
    last_complete_equity: Money | None = None
    last_complete_at: datetime | None = None
    benchmark_available: bool
    benchmark_equity: Money | None = None
    benchmark_at: datetime | None = None
    daily_pnl: Money | None = None
    daily_return: Ratio | None = None
    daily_pnl_reason: str | None = None


class PaperRecordFilters(PaperModel):
    source: OrderSource | None = None
    mode: ExecutionMode | None = None
    status: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    order_id: str | None = None
    stock_code: str | None = None
    #: Task 10 fixed range: a page is never larger than 100 records.
    limit: int = Field(default=50, ge=1, le=100)

    @model_validator(mode="after")
    def validate_range(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        if self.stock_code is not None:
            self.stock_code = normalize_stock_code(self.stock_code)
        return self


class PaperRecordPage(PaperModel):
    kind: Literal["orders", "fills", "cash_events", "corporate_actions", "points"]
    filters: PaperRecordFilters
    orders: list[OrderView] = Field(default_factory=list)
    fills: list[dict[str, Any]] = Field(default_factory=list)
    cash_events: list[dict[str, Any]] = Field(default_factory=list)
    corporate_actions: list[dict[str, Any]] = Field(default_factory=list)
    points: list[EquityPointView] = Field(default_factory=list)
    next_cursor: str | None = None


__all__ = [
    "ConfirmOrderRequest",
    "CycleSummary",
    "EngineHealth",
    "EquityPointView",
    "ExecutionMode",
    "IntradayRiskLimits",
    "IntradayRiskTarget",
    "IntradayRunRiskRequest",
    "IntradayRunRiskView",
    "Money",
    "OrderIntentRequest",
    "OrderSource",
    "OrderView",
    "PaperControlView",
    "PaperModel",
    "PaperPositionView",
    "PaperRecordFilters",
    "PaperRecordPage",
    "PaperSummaryView",
    "PositiveMoney",
    "PreviewView",
    "Ratio",
    "RiskSettingsView",
    "SaveRiskSettingRequest",
]
