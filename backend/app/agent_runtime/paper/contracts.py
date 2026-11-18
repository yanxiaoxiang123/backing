"""Shared immutable paper-ledger contracts.

These dataclasses are the single internal vocabulary used by the intraday
paper engine. API request/view models live in ``app.domain.paper``; nothing in
this module performs IO or touches the database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, Literal

Q4 = Decimal("0.0001")
FEE_VERSION = "paper-fees-v1"

OrderSide = Literal["buy", "sell"]
ExecutionMode = Literal["intraday_snapshot"]

#: Assets the intraday account can represent but the legacy daily projection
#: cannot.  Every other accounting blocker makes the complete valuation
#: untrustworthy.  This is the single classification entry used by control,
#: valuation and query projections.
SOFT_ACCOUNTING_BLOCKER_PREFIXES = (
    "corporate_action_receivable_unsettled:",
    "corporate_action_shares_pending:",
)


def is_soft_accounting_blocker(blocker: str) -> bool:
    return str(blocker).startswith(SOFT_ACCOUNTING_BLOCKER_PREFIXES)


def hard_accounting_blockers(blockers: Iterable[str]) -> list[str]:
    """Fail closed: anything that is not an explicitly representable asset."""

    return sorted(
        {
            str(blocker)
            for blocker in blockers
            if blocker and not is_soft_accounting_blocker(blocker)
        }
    )


def _q4(value: Decimal) -> Decimal:
    return value.quantize(Q4, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class OrderIntent:
    """Economic order parameters; the fingerprint ignores identities/timestamps."""

    stock_code: str
    side: OrderSide
    quantity: int
    limit_price: Decimal
    execution_mode: ExecutionMode = "intraday_snapshot"

    def __post_init__(self) -> None:
        if not self.stock_code:
            raise ValueError("stock_code is required")
        if self.side not in ("buy", "sell"):
            raise ValueError(f"unsupported side: {self.side!r}")
        if not isinstance(self.quantity, int) or isinstance(self.quantity, bool) or self.quantity <= 0:
            raise ValueError("quantity must be a positive integer")
        if not isinstance(self.limit_price, Decimal):
            raise TypeError("limit_price must be a Decimal")
        if not self.limit_price.is_finite() or self.limit_price <= 0:
            raise ValueError("limit_price must be a positive finite Decimal")
        if self.execution_mode != "intraday_snapshot":
            raise ValueError(f"unsupported execution_mode: {self.execution_mode!r}")
        object.__setattr__(self, "limit_price", _q4(self.limit_price))


def economic_fingerprint(intent: OrderIntent) -> str:
    """Stable SHA-256 over normalised economic parameters only."""
    import hashlib
    import json

    payload = {
        "stock_code": intent.stock_code,
        "side": intent.side,
        "quantity": intent.quantity,
        "limit_price": format(intent.limit_price, "f"),
        "execution_mode": intent.execution_mode,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class QuoteEvidence:
    stock_code: str
    last_price: Decimal
    previous_close: Decimal
    volume_shares: int
    market_at: datetime
    received_at: datetime
    source_id: str
    vendor: str
    fingerprint: str
    raw_payload: dict[str, Any] | None = None
    status: str = "ok"
    cache_age_ms: int | None = None
    stale: bool = False


@dataclass(frozen=True)
class SecurityRules:
    stock_code: str
    trade_date: date
    board: Literal["main_board"]
    ordinary_equity: bool
    suspended: bool
    tick_size: Decimal
    limit_up: Decimal
    limit_down: Decimal
    calendar_evidence_version: str | None = None
    security_status_version: str | None = None
    verified: bool = False

    def __post_init__(self) -> None:
        """Never let an incomplete observation masquerade as verified rules.

        A rule set may be constructed unverified (for diagnostics) without any
        versions, but ``verified=True`` requires both evidence versions and a
        usable tick/price-limit band.  Otherwise a missing calendar, security
        status or price limit could silently authorize execution.
        """
        if not self.stock_code:
            raise ValueError("stock_code is required")
        if self.verified:
            if not self.calendar_evidence_version or not self.security_status_version:
                raise ValueError(
                    "verified SecurityRules requires calendar and security-status "
                    "evidence versions"
                )
            for name in ("tick_size", "limit_up", "limit_down"):
                value = getattr(self, name)
                if (
                    not isinstance(value, Decimal)
                    or not value.is_finite()
                    or value <= 0
                ):
                    raise ValueError(
                        f"verified SecurityRules requires a positive finite {name}"
                    )
            if self.limit_up < self.limit_down:
                raise ValueError(
                    "verified SecurityRules requires limit_up >= limit_down"
                )


@dataclass(frozen=True)
class QuoteQualification:
    kind: Literal["baseline", "advance", "skip", "reset"]
    quote: QuoteEvidence
    reason: str | None = None


@dataclass(frozen=True)
class HoldingFacts:
    listed_quantity: int
    pending_quantity: int
    total_cost: Decimal
    avg_cost: Decimal


@dataclass(frozen=True)
class AccountFacts:
    account_id: str
    revision: int
    cash: Decimal
    initial_cash: Decimal
    receivable: Decimal
    listed_positions: dict[str, HoldingFacts] = field(default_factory=dict)
    pending_positions: dict[str, int] = field(default_factory=dict)
    cost_pool: dict[str, Decimal] = field(default_factory=dict)
    active_reservations: dict[str, Decimal] = field(default_factory=dict)
    #: order_id -> (stock_code, frozen sell shares); lets a pre-fill check
    #: exclude its own freeze without recomputing ledger state.
    active_share_reservations: dict[str, tuple[str, int]] = field(default_factory=dict)
    bought_today: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RiskSettingsSnapshot:
    version: int
    stops: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class CorporateActionTerms:
    stock_code: str
    business_key: str
    action_type: Literal["cash_dividend", "bonus"]
    record_date: date
    ex_date: date
    pay_date: date | None
    listing_date: date | None
    cash_per_share: Decimal = Decimal("0.0000")
    bonus_ratio: Decimal = Decimal("0.0000")
    tax_rate: Decimal = Decimal("0.0000")
    implemented: bool = False
    source_id: str = ""
    vendor: str = ""
    announced_at: datetime | None = None
    observed_at: datetime | None = None
    checksum: str = ""


@dataclass(frozen=True)
class CorporateActionBundle:
    terms: tuple[CorporateActionTerms, ...] = ()
    # "verified_empty" and "missing" must never be collapsed into one another.
    verified_empty: frozenset[str] = frozenset()
    missing: frozenset[str] = frozenset()
    covered: frozenset[str] = frozenset()
    synced_at: datetime | None = None
    unresolved_reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExecutionFacts:
    account_revision: int
    quotes: dict[str, QuoteEvidence] = field(default_factory=dict)
    rules: dict[str, SecurityRules] = field(default_factory=dict)
    prior_volumes: dict[str, int] = field(default_factory=dict)
    actions: CorporateActionBundle = field(default_factory=CorporateActionBundle)
    observed_at: datetime | None = None


@dataclass(frozen=True)
class FeeBreakdown:
    commission: Decimal
    stamp_tax: Decimal
    transfer_fee: Decimal
    total: Decimal
    fee_version: str = FEE_VERSION


@dataclass(frozen=True)
class MatchDecision:
    eligible: bool
    price: Decimal | None = None
    reason: str | None = None
    fees: FeeBreakdown | None = None


@dataclass(frozen=True)
class RiskDecision:
    allowed: bool
    reason_code: str
    required_cash: Decimal = Decimal("0.0000")
    required_shares: int = 0
    estimated_fees: FeeBreakdown | None = None
    stop_risk: Decimal = Decimal("0.0000")
    engine_version: str = "portfolio-risk-intraday-v1"
    policy_version: str = "paper-policy-v1"
    settings_version: int = 0
    account_revision: int = 0
    input_fingerprint: str = ""


@dataclass(frozen=True)
class CorporateSettlementResult:
    processed: int = 0
    blockers: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReplayState:
    cash: Decimal = Decimal("0.0000")
    listed_quantities: dict[str, int] = field(default_factory=dict)
    pending_quantities: dict[str, int] = field(default_factory=dict)
    total_costs: dict[str, Decimal] = field(default_factory=dict)
    receivable: Decimal = Decimal("0.0000")
    reservations: dict[str, Decimal] = field(default_factory=dict)
    last_ledger_seq: int = 0


@dataclass(frozen=True)
class ReplayAudit:
    ok: bool
    differences: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
