"""The independent intraday risk engine and account-wide settings versioning.

Design 7/7.1: server-capped limits, exact manual quantities, conservative
agent lot sizing, a narrow pure-reduction exception, receivable/pending-share
accounting, and explicit engine-version dispatch between daily and intraday
risk artifacts.
"""

import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.agent_runtime import artifacts
from app.agent_runtime.paper.contracts import (
    AccountFacts,
    ExecutionFacts,
    HoldingFacts,
    OrderIntent,
    QuoteEvidence,
    RiskSettingsSnapshot,
    SecurityRules,
    economic_fingerprint,
)
from app.agent_runtime.paper.errors import (
    PaperIntradayRiskEvidenceInvalid,
    PaperRiskSettingsChanged,
    PaperRiskSettingsMismatch,
)
from app.agent_runtime.paper.risk_settings import get_risk_settings, save_risk_setting
from app.agent_runtime.stores import create_stores
from app.domain.paper import IntradayRunRiskRequest
from app.domain.risk import RiskLimits
from app.models.agent_runtime import AgentRun, ArtifactRecord
from app.models.paper_trading import PaperAccount, PaperPosition
from app.services.market_data import digest
from app.services.paper_intraday_risk import (
    ENGINE_VERSION,
    assess_intraday_run_risk,
    evaluate_intraday_risk,
    validate_intraday_risk_artifact,
)
from app.services.paper_order_risk import validate_order_risk

CODE = "sh.600000"
OTHER = "sh.600001"
TRADE_DATE = date(2026, 11, 17)
OBSERVED = datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc)  # 10:00 Asia/Shanghai
NOW = OBSERVED


def _quote(
    code: str = CODE,
    *,
    last: str = "10.0000",
    previous: str = "10.0000",
    market_at: datetime | None = None,
    received_at: datetime | None = None,
    status: str = "ok",
    stale: bool = False,
) -> QuoteEvidence:
    return QuoteEvidence(
        stock_code=code,
        last_price=Decimal(last),
        previous_close=Decimal(previous),
        volume_shares=1_000_000,
        market_at=market_at or OBSERVED - timedelta(seconds=3),
        received_at=received_at or OBSERVED - timedelta(seconds=2),
        source_id=f"tencent:{code}:{OBSERVED.isoformat()}",
        vendor="tencent",
        fingerprint=f"fp-{code}-{last}",
        status=status,
        stale=stale,
    )


def _rules(
    code: str = CODE,
    *,
    trade_date: date = TRADE_DATE,
    limit_up: str = "11.0000",
    limit_down: str = "9.0000",
    tick: str = "0.0100",
    suspended: bool = False,
    verified: bool = True,
) -> SecurityRules:
    return SecurityRules(
        stock_code=code,
        trade_date=trade_date,
        board="main_board",
        ordinary_equity=True,
        suspended=suspended,
        tick_size=Decimal(tick),
        limit_up=Decimal(limit_up),
        limit_down=Decimal(limit_down),
        calendar_evidence_version="calendar-v1",
        security_status_version="security-v1",
        verified=verified,
    )


def _account(
    *,
    cash: str = "100000.0000",
    receivable: str = "0.0000",
    listed: dict[str, int] | None = None,
    pending: dict[str, int] | None = None,
    bought: dict[str, int] | None = None,
    reservations: dict[str, str] | None = None,
    share_reservations: dict[str, tuple[str, int]] | None = None,
    revision: int = 0,
) -> AccountFacts:
    listed = listed or {}
    pending = pending or {}
    listed_positions: dict[str, HoldingFacts] = {}
    pending_positions: dict[str, int] = {}
    for code in sorted(set(listed) | set(pending)):
        listed_quantity = int(listed.get(code, 0))
        pending_quantity = int(pending.get(code, 0))
        listed_positions[code] = HoldingFacts(
            listed_quantity=listed_quantity,
            pending_quantity=pending_quantity,
            total_cost=Decimal("0.0000"),
            avg_cost=Decimal("0.0000"),
        )
        if pending_quantity > 0:
            pending_positions[code] = pending_quantity
    return AccountFacts(
        account_id="default",
        revision=revision,
        cash=Decimal(cash),
        initial_cash=Decimal("1000000.0000"),
        receivable=Decimal(receivable),
        listed_positions=listed_positions,
        pending_positions=pending_positions,
        cost_pool={},
        active_reservations={
            key: Decimal(value) for key, value in (reservations or {}).items()
        },
        active_share_reservations=dict(share_reservations or {}),
        bought_today=dict(bought or {}),
    )


def _facts(
    quotes: dict[str, QuoteEvidence],
    rules: dict[str, SecurityRules],
    *,
    revision: int = 0,
    prior: dict[str, int] | None = None,
    observed: datetime = OBSERVED,
) -> ExecutionFacts:
    return ExecutionFacts(
        account_revision=revision,
        quotes=quotes,
        rules=rules,
        prior_volumes=prior if prior is not None else {
            code: 1_000_000 for code in quotes
        },
        observed_at=observed,
    )


def _settings(stops: dict[str, str] | None = None, version: int = 1) -> RiskSettingsSnapshot:
    return RiskSettingsSnapshot(
        version=version,
        stops={code: Decimal(value) for code, value in (stops or {}).items()},
    )


PERMISSIVE = RiskLimits(
    max_single_weight=1,
    max_gross_weight=1,
    minimum_cash_weight=0,
    max_position_loss=1,
    max_portfolio_loss=1,
    max_participation=1,
)


def test_manual_quantity_is_not_resized():
    account = _account()
    facts = _facts({CODE: _quote()}, {CODE: _rules()})
    settings = _settings({CODE: "0.0500"}, version=7)

    decision = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
    )
    assert decision.allowed, decision.reason_code
    assert decision.required_shares == 100
    assert decision.required_cash == Decimal("1005.0100")
    assert decision.engine_version == "portfolio-risk-intraday-v1"
    assert decision.settings_version == 7

    # A non-lot manual quantity is rejected, never silently rounded.
    invalid = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 137, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
    )
    assert not invalid.allowed
    assert invalid.reason_code == "buy_lot_size"
    assert invalid.required_shares == 137


def test_fill_excludes_own_reservation():
    account = _account(
        cash="92000.0000",
        reservations={"own-order": "91900.0000"},
    )
    facts = _facts({CODE: _quote()}, {CODE: _rules()})
    settings = _settings({CODE: "0.0500"})

    without_exclusion = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
    )
    assert not without_exclusion.allowed
    assert without_exclusion.reason_code == "insufficient_cash"

    decision = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
        exclude_order_id="own-order",
        fill_price=Decimal("9.9000"),
    )
    assert decision.allowed, decision.reason_code
    # The actual fill price, not the order's 10.00 limit, sets required cash.
    assert decision.required_cash == Decimal("995.0099")


def test_unconfigured_concentrated_position_can_reduce():
    # 20,000 / 120,000 = 16.7%: already above the 15% concentration cap.
    account = _account(cash="100000.0000", listed={CODE: 2000})
    facts = _facts({CODE: _quote()}, {CODE: _rules()})
    settings = _settings({}, version=0)

    buy = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
    )
    assert not buy.allowed
    assert buy.reason_code == "risk_settings_missing"

    reduce = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 500, Decimal("10.0000")),
        account,
        facts,
        settings,
        RiskLimits(),
    )
    assert reduce.allowed, reduce.reason_code
    assert reduce.required_shares == 500


def test_legacy_over_cap_target_can_reduce_via_assessment(
    paper_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    from app.agent_runtime.paper.ledger import read_account_facts
    from app.models.paper_trading import PaperPosition

    db = paper_db
    db.add(AgentRun(run_id="run-reduce", objective="legacy concentration"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=2000,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("20000.0000"),
        )
    )
    db.commit()
    current = read_account_facts(db, now=NOW)
    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.1600",
                    "reason": "reduce a legacy position that is still above the cap",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 0,
        }
    )
    view = assess_intraday_run_risk(
        db,
        "run-reduce",
        request,
        facts=_facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision),
        now=NOW,
    )
    assert not view.rejected, view.rejection_reasons
    assert len(view.orders) == 1
    order = view.orders[0]
    assert order.side == "sell"
    # Equity 120,000; 16% -> 1,920 -> 1,900 shares; 2,000 held -> sell 100.
    assert order.quantity == 100
    assert get_risk_settings(db).stops == {}


def test_pending_shares_and_receivable_risk():
    # Pending bonus shares count in the concentration exposure.
    pending_account = _account(
        cash="100000.0000",
        listed={CODE: 0},
        pending={CODE: 1000},
    )
    facts = _facts({CODE: _quote()}, {CODE: _rules()})
    concentrated = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 700, Decimal("10.0000")),
        pending_account,
        facts,
        _settings({CODE: "0.0500"}),
        RiskLimits(),
    )
    assert not concentrated.allowed
    assert concentrated.reason_code == "single_position_limit"

    # Pending shares also count in the single-position stop-loss budget.
    stop_budget = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 200, Decimal("10.0000")),
        pending_account,
        facts,
        _settings({CODE: "0.1000"}),
        RiskLimits(),
    )
    assert not stop_budget.allowed
    assert stop_budget.reason_code == "position_stop_risk_limit"

    # Receivables are equity but must not fund a purchase.
    empty_cash = _account(cash="0.0000", receivable="100000.0000")
    unfunded = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
        empty_cash,
        facts,
        _settings({CODE: "0.0500"}),
        RiskLimits(),
    )
    assert not unfunded.allowed
    assert unfunded.reason_code == "insufficient_cash"

    # Receivables raise equity and therefore the 10% cash reserve, while the
    # spendable cash remains only 20,000.
    receivable_account = _account(cash="20000.0000", receivable="100000.0000")
    reserve = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 1100, Decimal("10.0000")),
        receivable_account,
        facts,
        _settings({CODE: "0.0500"}),
        RiskLimits(),
    )
    assert not reserve.allowed
    assert reserve.reason_code == "minimum_cash_limit"


def test_account_facts_expose_remaining_share_freeze(paper_db):
    from app.agent_runtime.paper.ledger import read_account_facts, reserve_order
    from app.models.paper_trading import PaperOrder, PaperPosition

    db = paper_db
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=100,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1000.0000"),
        )
    )
    order = PaperOrder(
        order_id="sell-freeze",
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=CODE,
        side="sell",
        quantity=100,
        limit_price=Decimal("10.0000"),
        status="open",
    )
    db.add(order)
    db.commit()
    reserve_order(db, order, now=OBSERVED)
    facts = read_account_facts(db, now=OBSERVED)
    assert facts.active_share_reservations == {"sell-freeze": (CODE, 100)}
    assert facts.active_reservations == {}


def test_pure_reduce_still_checks_t1_fees_and_cash():
    settings = _settings({}, version=0)

    # T+1: same-day bought shares cannot be sold even as a pure reduction.
    t1_account = _account(
        cash="100000.0000",
        listed={CODE: 100},
        bought={CODE: 100},
    )
    t1 = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 100, Decimal("10.0000")),
        t1_account,
        _facts({CODE: _quote()}, {CODE: _rules()}),
        settings,
        RiskLimits(),
    )
    assert not t1.allowed
    assert t1.reason_code == "t_plus_one"

    # Another order's share freeze blocks a reduction; the fill check for that
    # very order excludes its own freeze rather than counting it twice.
    frozen_account = _account(
        cash="100000.0000",
        listed={CODE: 200},
        share_reservations={"other-order": (CODE, 100)},
    )
    frozen = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 200, Decimal("10.0000")),
        frozen_account,
        _facts({CODE: _quote()}, {CODE: _rules()}),
        settings,
        RiskLimits(),
    )
    assert not frozen.allowed
    assert frozen.reason_code == "sell_shares_frozen"
    own_freeze = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 200, Decimal("10.0000")),
        frozen_account,
        _facts({CODE: _quote()}, {CODE: _rules()}),
        settings,
        RiskLimits(),
        exclude_order_id="other-order",
        fill_price=Decimal("10.0000"),
    )
    assert own_freeze.allowed, own_freeze.reason_code

    # Fees are charged even for a tiny liquidation; cash may never go negative.
    penny_account = _account(cash="0.0000", listed={CODE: 100})
    penny_quote = _quote(last="0.0100", previous="0.0100")
    penny_rules = _rules(limit_up="0.0200", limit_down="0.0100")
    fees = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 100, Decimal("0.0100")),
        penny_account,
        _facts({CODE: penny_quote}, {CODE: penny_rules}),
        settings,
        RiskLimits(),
    )
    assert not fees.allowed
    assert fees.reason_code == "insufficient_cash"

    # The reduction exception does not bypass the trading session.
    outside = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)  # 20:00 Shanghai
    outside_decision = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 100, Decimal("10.0000")),
        t1_account,
        _facts(
            {CODE: _quote()},
            {CODE: _rules()},
            observed=outside,
        ),
        settings,
        RiskLimits(),
    )
    assert not outside_decision.allowed
    assert outside_decision.reason_code == "outside_trading_session"

    # It also does not bypass verified security rules.
    missing_rules = evaluate_intraday_risk(
        OrderIntent(CODE, "sell", 100, Decimal("10.0000")),
        _account(cash="100000.0000", listed={CODE: 100}),
        _facts({CODE: _quote()}, {}),
        settings,
        RiskLimits(),
    )
    assert not missing_rules.allowed
    assert missing_rules.reason_code == "rules_missing"


def test_limits_cannot_be_relaxed(paper_db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db

    # A permissive client limit cannot authorize a 19% single position.
    decision = evaluate_intraday_risk(
        OrderIntent(CODE, "buy", 1900, Decimal("10.0000")),
        _account(),
        _facts({CODE: _quote()}, {CODE: _rules()}),
        _settings({CODE: "0.0500"}),
        PERMISSIVE,
    )
    assert not decision.allowed
    assert decision.reason_code == "single_position_limit"

    db.add(AgentRun(run_id="run-limits", objective="risk limits"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.2000",
                    "stop_loss_pct": "0.0500",
                    "reason": "client asks for a position above the server cap",
                }
            ],
            "limits": {
                "max_single_weight": "1.0000",
                "max_gross_weight": "1.0000",
                "minimum_cash_weight": "0.0000",
                "max_position_loss": "1.0000",
                "max_portfolio_loss": "1.0000",
                "max_participation": "1.0000",
            },
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 1,
        }
    )
    view = assess_intraday_run_risk(
        db,
        "run-limits",
        request,
        facts=_facts({CODE: _quote()}, {CODE: _rules()}, revision=1),
        now=NOW,
    )
    assert view.rejected
    assert any(
        reason.startswith("target_weight_exceeds_limit")
        for reason in view.rejection_reasons
    )
    assert view.orders == []

    record = db.get(ArtifactRecord, view.risk_artifact_id)
    payload = json.loads(
        artifacts.read_artifact("run-limits", artifacts.filename_of(record.uri))
    )
    assert payload["engine_version"] == ENGINE_VERSION
    assert payload["evidence"]["effective_limits"]["max_single_weight"] == "0.1500"


def test_agent_buy_rounds_delta_to_whole_lots(paper_db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(AgentRun(run_id="run-lot", objective="whole-lot suggestion"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.add(
        PaperPosition(
            stock_code=CODE,
            quantity=150,
            pending_quantity=0,
            avg_cost=Decimal("10.0000"),
            total_cost=Decimal("1500.0000"),
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )
    from app.agent_runtime.paper.ledger import read_account_facts

    current = read_account_facts(db, now=NOW)
    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.0500",
                    "stop_loss_pct": "0.0500",
                    "reason": "target above an odd-lot holding",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 1,
        }
    )
    facts = _facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision)
    view = assess_intraday_run_risk(
        db, "run-lot", request, facts=facts, now=NOW, persist=False
    )
    assert not view.rejected, view.rejection_reasons
    assert len(view.orders) == 1
    # 150 held, target 500: delta 350 is floored to 300 before evaluation.
    assert view.orders[0].quantity == 300

    position = db.query(PaperPosition).filter_by(stock_code=CODE).one()
    position.quantity = 450
    db.query(PaperAccount).one().cash = Decimal("95500.0000")
    db.commit()
    current = read_account_facts(db, now=NOW)
    near_target = assess_intraday_run_risk(
        db,
        "run-lot",
        request,
        facts=_facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision),
        now=NOW,
        persist=False,
    )
    # Equity 100,000 -> target 500; 450 held leaves less than one lot.  This is
    # "already within one lot", not a rejection and not an order.
    assert not near_target.rejected, near_target.rejection_reasons
    assert near_target.orders == []


def test_non_positive_limit_price_is_rejected(paper_db, tmp_path, monkeypatch):
    for invalid in ("0.0000", "-1.0000"):
        with pytest.raises(ValidationError):
            IntradayRunRiskRequest.model_validate(
                {
                    "targets": [
                        {
                            "stock_code": CODE,
                            "target_weight": "0.0500",
                            "stop_loss_pct": "0.0500",
                            "reason": "invalid limit price",
                        }
                    ],
                    "limit_prices": {CODE: invalid},
                    "risk_settings_version": 0,
                }
            )

    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(AgentRun(run_id="run-price", objective="invalid price"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )
    from app.agent_runtime.paper.ledger import read_account_facts

    current = read_account_facts(db, now=NOW)
    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.0500",
                    "stop_loss_pct": "0.0500",
                    "reason": "direct/in-memory caller",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 1,
        }
    )
    # A direct caller can mutate the validated model; the service must still
    # refuse deterministically instead of dividing by zero or raising.
    request.limit_prices = {CODE: Decimal("0.0000")}
    view = assess_intraday_run_risk(
        db,
        "run-price",
        request,
        facts=_facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision),
        now=NOW,
        persist=False,
    )
    assert view.rejected
    assert any(
        reason.startswith("limit_price_invalid") for reason in view.rejection_reasons
    )
    assert view.orders == []


def test_assessment_without_persist_keeps_caller_transaction(
    paper_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )

    # A pending write from the caller must survive the in-memory assessment.
    db.add(AgentRun(run_id="run-memory", objective="in-memory assessment"))
    db.flush()
    from app.agent_runtime.paper.ledger import read_account_facts

    current = read_account_facts(db, now=NOW)
    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.0500",
                    "stop_loss_pct": "0.0500",
                    "reason": "in-memory approval re-check",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 1,
        }
    )
    view = assess_intraday_run_risk(
        db,
        "run-memory",
        request,
        facts=_facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision),
        now=NOW,
        persist=False,
    )
    assert not view.rejected, view.rejection_reasons
    assert view.risk_artifact_id == 0
    assert len(view.orders) == 1
    assert db.query(ArtifactRecord).count() == 0
    assert db.in_transaction() is True

    db.rollback()
    assert db.query(AgentRun).filter_by(run_id="run-memory").first() is None


def test_setting_change_invalidates_old_preview_and_proposal(
    paper_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(AgentRun(run_id="run-version", objective="versioned risk"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    from app.agent_runtime.paper.ledger import read_account_facts

    current = read_account_facts(db, now=NOW)
    assert current.revision == 1

    request = IntradayRunRiskRequest.model_validate(
        {
            "targets": [
                {
                    "stock_code": CODE,
                    "target_weight": "0.0500",
                    "stop_loss_pct": "0.0500",
                    "reason": "small explicit target",
                }
            ],
            "limit_prices": {CODE: "10.0000"},
            "risk_settings_version": 1,
        }
    )
    facts = _facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision)
    view = assess_intraday_run_risk(db, "run-version", request, facts=facts, now=NOW)
    assert not view.rejected, view.rejection_reasons
    assert len(view.orders) == 1
    assert view.engine_version == "portfolio-risk-intraday-v1"
    assert view.risk_settings_version == 1
    assert view.account_revision == 1
    intent = view.orders[0]

    record = db.get(ArtifactRecord, view.risk_artifact_id)
    payload = json.loads(
        artifacts.read_artifact("run-version", artifacts.filename_of(record.uri))
    )
    assert payload["orders"][0]["economic_fingerprint"] == economic_fingerprint(
        intent
    )
    assert payload["orders"][0]["sizing_reasons"]
    assert payload["evidence_sha256"] == digest(payload["evidence"])

    # The old artifact is valid only against the settings version it bound.
    validated = validate_intraday_risk_artifact(
        db,
        run_id="run-version",
        risk_artifact_id=view.risk_artifact_id,
        intent=intent,
        now=NOW,
    )
    assert validated["risk_settings_version"] == 1
    assert validated["engine_version"] == "portfolio-risk-intraday-v1"

    save_risk_setting(
        db, CODE, Decimal("0.0800"), expected_version=1, actor="alice", now=NOW
    )
    db.commit()
    assert get_risk_settings(db).version == 2

    with pytest.raises(PaperRiskSettingsChanged) as changed:
        validate_intraday_risk_artifact(
            db,
            run_id="run-version",
            risk_artifact_id=view.risk_artifact_id,
            intent=intent,
            now=NOW,
        )
    assert changed.value.error_code == "risk_settings_changed"

    with pytest.raises(PaperRiskSettingsChanged):
        assess_intraday_run_risk(db, "run-version", request, facts=facts, now=NOW)


def test_agent_stop_must_match_saved_setting(paper_db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(AgentRun(run_id="run-stop", objective="stop mismatch"))
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("100000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()
    save_risk_setting(
        db, CODE, Decimal("0.0500"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    from app.agent_runtime.paper.ledger import read_account_facts

    current = read_account_facts(db, now=NOW)
    facts = _facts({CODE: _quote()}, {CODE: _rules()}, revision=current.revision)

    def request_with(stop: str | None) -> IntradayRunRiskRequest:
        target = {
            "stock_code": CODE,
            "target_weight": "0.0500",
            "reason": "explicit target",
        }
        if stop is not None:
            target["stop_loss_pct"] = stop
        return IntradayRunRiskRequest.model_validate(
            {
                "targets": [target],
                "limit_prices": {CODE: "10.0000"},
                "risk_settings_version": 1,
            }
        )

    with pytest.raises(PaperRiskSettingsMismatch) as mismatch:
        assess_intraday_run_risk(
            db, "run-stop", request_with("0.0800"), facts=facts, now=NOW
        )
    assert mismatch.value.error_code == "risk_settings_mismatch"

    # Omitting the stop uses the saved account-wide assumption; it does not
    # create or overwrite one.
    view = assess_intraday_run_risk(
        db, "run-stop", request_with(None), facts=facts, now=NOW
    )
    assert not view.rejected, view.rejection_reasons
    assert get_risk_settings(db).stops[CODE] == Decimal("0.0500")
    assert get_risk_settings(db).version == 1
    # Assessment never implicitly saves/changes an account-wide assumption.
    from app.models.paper_trading import PaperRiskSettings

    assert db.query(PaperRiskSettings).count() == 1


def test_artifact_engine_version_is_dispatched(paper_db, tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "_ROOT", tmp_path / "artifacts")
    db = paper_db
    db.add(AgentRun(run_id="run-engine", objective="engine dispatch"))
    db.commit()

    daily = artifacts.emit_artifact(
        create_stores(db),
        "run-engine",
        "portfolio_risk_assessment",
        "risk-daily.json",
        {
            "engine_version": "portfolio-risk-v1",
            "run_id": "run-engine",
            "as_of": NOW.isoformat(),
            "execution_mode": "intraday_snapshot",
            "rejected": False,
            "orders": [],
            "evidence": {},
            "evidence_sha256": digest({}),
        },
    )
    assert daily is not None
    with pytest.raises(PaperIntradayRiskEvidenceInvalid) as daily_error:
        validate_intraday_risk_artifact(
            db,
            run_id="run-engine",
            risk_artifact_id=daily["id"],
            intent=OrderIntent(CODE, "buy", 100, Decimal("10.0000")),
            now=NOW,
        )
    assert daily_error.value.error_code == "paper_risk_evidence_invalid"
    assert "portfolio-risk-intraday-v1" in daily_error.value.detail

    intraday = artifacts.emit_artifact(
        create_stores(db),
        "run-engine",
        "portfolio_risk_assessment",
        "risk-intraday.json",
        {
            "engine_version": "portfolio-risk-intraday-v1",
            "run_id": "run-engine",
            "as_of": NOW.isoformat(),
            "execution_mode": "intraday_snapshot",
            "rejected": False,
            "orders": [],
            "evidence": {},
            "evidence_sha256": digest({}),
        },
    )
    assert intraday is not None
    # The legacy daily entry point must not accept an intraday artifact.
    with pytest.raises(ValueError, match="盘中"):
        validate_order_risk(
            db,
            run_id="run-engine",
            risk_artifact_id=intraday["id"],
            stock_code=CODE,
            side="buy",
            quantity=100,
            at=NOW,
            stage="propose",
        )


def test_risk_fingerprint_and_account_payload_cover_share_freezes():
    """Two accounts differing only in sell freezes must not share a fingerprint."""

    from app.services import paper_intraday_risk as engine

    facts = _facts({CODE: _quote()}, {CODE: _rules()})
    settings = _settings({CODE: "0.0500"}, version=1)
    intent = OrderIntent(CODE, "sell", 100, Decimal("10.0000"))

    one = _account(
        cash="100000.0000",
        listed={CODE: 1000},
        share_reservations={"ord-a": (CODE, 100)},
    )
    two = _account(
        cash="100000.0000",
        listed={CODE: 1000},
        share_reservations={"ord-b": (CODE, 300)},
    )

    first = evaluate_intraday_risk(intent, one, facts, settings, PERMISSIVE)
    second = evaluate_intraday_risk(intent, two, facts, settings, PERMISSIVE)
    assert first.input_fingerprint != second.input_fingerprint

    payload = engine._account_payload(one)
    assert payload["active_share_reservations"] == {
        "ord-a": {"stock_code": CODE, "shares": 100}
    }
    assert payload["revision"] == one.revision

    fingerprint_payload = engine._fingerprint(
        intent,
        one,
        facts,
        settings,
        engine._bounded_limits(PERMISSIVE),
        exclude_order_id=None,
        fill_price=None,
    )
    assert isinstance(fingerprint_payload, str) and fingerprint_payload
