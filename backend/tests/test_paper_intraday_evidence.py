"""Execution quote evidence: provider decimals, per-security times, verified rules.

All market facts come from the isolated ``paper_db`` fixture and a monkeypatched
in-process quote envelope. No test opens a network connection.
"""

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.agent_runtime.paper.contracts import (
    CorporateActionBundle,
    OrderIntent,
    SecurityRules,
)
from app.agent_runtime.paper.evidence import load_execution_facts, normalize_quote
from app.models.paper_trading import PaperAccount, PaperRiskCheck
from app.agent_runtime.paper.intraday_rules import (
    display_age_seconds,
    is_continuous_trading,
    quote_age_seconds,
)
from app.services.market_data import (
    naive_utc,
    open_sessions,
    store_bars,
    store_calendar,
    store_security,
    store_session_statuses,
)
from app.services.realtime_service import FetchResult

SHANGHAI = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 17, 1, 30, 12, tzinfo=timezone.utc)  # 09:30:12 Shanghai


@pytest.fixture(autouse=True)
def _no_live_metadata_sync(monkeypatch):
    """This suite injects market facts; a metadata provider is never opened."""
    from app.agent_runtime.paper import corporate_actions

    def unavailable(*args, **kwargs):
        raise RuntimeError("metadata sync is unavailable in evidence tests")

    monkeypatch.setattr(corporate_actions, "sync_corporate_metadata", unavailable)


def _row(
    code: str,
    market_at: str,
    *,
    lots: str = "123",
    last: str = "10.00",
    previous: str = "9.90",
) -> dict:
    return {
        "symbol": code,
        "close": float(last),
        "prev_close": float(previous),
        "volume": 123,
        "market_at": market_at,
        "execution": {
            "last_price": last,
            "previous_close": previous,
            "volume_lots": lots,
            "market_at": market_at,
        },
    }


def _seed_market(
    db,
    code: str,
    now: datetime,
    *,
    calendar_row: bool = True,
    calendar_open: bool = True,
    status_row: bool = True,
    suspended: bool = False,
    is_st: bool = False,
    name: str = "fixture",
    prior_close: str = "10.00",
    listed_on: str = "2020-01-01",
    delisted_on: str | None = None,
    status: str = "listed",
) -> None:
    day = now.astimezone(SHANGHAI).date()
    start = day - timedelta(days=40)
    exchange = code.split(".")[0]
    rows = []
    for offset in range(41):
        current = start + timedelta(days=offset)
        is_open = current.weekday() < 5
        if current == day:
            if not calendar_row:
                continue
            is_open = calendar_open
        rows.append({"date": current, "is_open": is_open})
    store_calendar(db, exchange, rows, provider="fixture-calendar")
    previous_session = max(
        row["date"] for row in rows if row["is_open"] and row["date"] < day
    )
    observed = datetime.combine(previous_session, time(0, 0))
    store_bars(
        db,
        code,
        [
            {
                "date": previous_session,
                "open": prior_close,
                "high": prior_close,
                "low": prior_close,
                "close": prior_close,
                "volume": 1_000_000,
                "is_st": is_st,
                "suspended": False,
            }
        ],
        provider="fixture-bars",
        observed_at=observed,
    )
    store_security(
        db,
        {
            "stock_code": code,
            "name": name,
            "status": status,
            "listed_on": listed_on,
            "delisted_on": delisted_on,
            "effective_date": start,
        },
        provider="fixture-status",
        observed_at=observed,
    )
    if status_row:
        store_session_statuses(
            db,
            [{"stock_code": code, "date": day, "suspended": suspended}],
            provider="fixture-status",
            observed_at=naive_utc(now),
        )
    db.commit()


def _fetch(
    db,
    monkeypatch,
    rows,
    *,
    now: datetime = NOW,
    status: str = "ok",
    stale: bool = False,
    provider: str = "tencent",
    clock=None,
):
    from app.agent_runtime.paper import evidence as evidence_module

    result = FetchResult(
        status=status,
        data=list(rows),
        provider=provider,
        fetched_at=now.timestamp(),
        market_at=min((row.get("market_at") for row in rows), default=None),
        stale=stale,
    )
    monkeypatch.setattr(
        evidence_module.realtime_service,
        "fetch_quotes",
        lambda symbols: result,
    )
    return load_execution_facts(
        db,
        {row["symbol"] for row in rows},
        now=now,
        clock=clock or (lambda: now),
    )


def test_facts_observation_time_is_captured_after_fetch(paper_db, monkeypatch):
    """A slow provider request must age the evidence, not the pre-fetch clock."""

    from app.agent_runtime.paper import evidence as evidence_module

    code = "sh.600000"
    _seed_market(paper_db, code, NOW)
    row = _row(code, "2026-11-17T09:30:10+08:00")
    result = FetchResult(
        status="ok",
        data=[row],
        provider="tencent",
        fetched_at=NOW.timestamp(),
        market_at=row["market_at"],
        stale=False,
    )
    clock = [NOW]

    def slow_fetch(symbols):
        clock[0] = NOW + timedelta(seconds=5)
        return result

    monkeypatch.setattr(evidence_module.realtime_service, "fetch_quotes", slow_fetch)
    facts = load_execution_facts(
        paper_db, {code}, now=NOW, clock=lambda: clock[0]
    )
    assert facts.observed_at == NOW + timedelta(seconds=5)
    assert facts.quotes[code].market_at == datetime(
        2026, 11, 17, 1, 30, 10, tzinfo=timezone.utc
    )


def test_each_security_uses_own_market_time(paper_db, monkeypatch):
    first, second = "sh.600000", "sz.000001"
    for code in (first, second):
        _seed_market(paper_db, code, NOW)
    facts = _fetch(
        paper_db,
        monkeypatch,
        [
            _row(first, "2026-11-17T09:30:10+08:00"),
            _row(second, "2026-11-17T09:30:01+08:00"),
        ],
    )

    assert facts.observed_at == NOW
    assert facts.quotes[first].market_at == datetime(
        2026, 11, 17, 1, 30, 10, tzinfo=timezone.utc
    )
    assert facts.quotes[second].market_at == datetime(
        2026, 11, 17, 1, 30, 1, tzinfo=timezone.utc
    )
    # The envelope's batch market_at is the minimum; neither security may use it.
    assert facts.quotes[first].market_at != facts.quotes[second].market_at
    assert facts.quotes[first].source_id != facts.quotes[second].source_id
    # Verified rules carry both evidence versions and the previous session's
    # capacity volume.
    for code in (first, second):
        rule = facts.rules[code]
        assert rule.verified is True
        assert rule.trade_date == date(2026, 11, 17)
        assert rule.calendar_evidence_version
        assert rule.security_status_version
        assert rule.limit_up == Decimal("11.0000")
        assert rule.limit_down == Decimal("9.0000")
        assert facts.prior_volumes[code] == 1_000_000


def test_volume_lots_normalized_to_shares():
    quote = normalize_quote(
        _row("sh.600000", "2026-11-17T09:30:01+08:00", lots="123"),
        received_at=NOW,
        provider="tencent",
    )
    assert quote.volume_shares == 12_300
    assert quote.last_price == Decimal("10.0000")
    assert quote.previous_close == Decimal("9.9000")
    assert quote.market_at == datetime(2026, 11, 17, 1, 30, 1, tzinfo=timezone.utc)
    # Display fields stay untouched, including the provider's lot count.
    assert quote.raw_payload["volume"] == 123
    assert quote.raw_payload["execution"]["volume_lots"] == "123"


def test_normalize_quote_rejects_float_execution_values():
    row = _row("sh.600000", "2026-11-17T09:30:01+08:00")
    row["execution"]["last_price"] = 10.0
    with pytest.raises(ValueError, match="binary float"):
        normalize_quote(row, received_at=NOW, provider="tencent")


def test_normalize_quote_rejects_unsupported_provider_or_missing_execution():
    row = _row("sh.600000", "2026-11-17T09:30:01+08:00")
    with pytest.raises(ValueError, match="provider"):
        normalize_quote(row, received_at=NOW, provider="mootdx")

    missing = dict(row)
    missing.pop("execution")
    with pytest.raises(ValueError, match="execution"):
        normalize_quote(missing, received_at=NOW, provider="tencent")


@pytest.mark.parametrize(
    "offset_us, expected_kind",
    [
        (-2_000_000, "baseline"),
        (0, "baseline"),
        (10_000_000, "baseline"),
        (-2_001_000, "skip"),
        (10_001_000, "skip"),
    ],
    ids=["future-2", "now", "age-10", "future-2.001", "age-10.001"],
)
def test_age_boundaries(offset_us, expected_kind):
    from app.agent_runtime.paper.intraday_rules import qualify_quote

    now = datetime(2026, 11, 17, 2, 0, 10, tzinfo=timezone.utc)  # 10:00:10 Shanghai
    market_at = now - timedelta(microseconds=offset_us)
    quote = normalize_quote(
        _row("sh.600000", market_at.isoformat()),
        received_at=now,
        provider="tencent",
    )
    result = qualify_quote(None, quote, now=now)
    assert result.kind == expected_kind
    if expected_kind == "skip":
        assert result.reason == "quote_age_out_of_bounds"

    raw_age = quote_age_seconds(now, market_at)
    assert raw_age == Decimal(offset_us) / Decimal(1_000_000)
    assert display_age_seconds(now, market_at) == max(0, offset_us // 1_000_000)


def test_ipo_initial_sessions_have_no_ordinary_price_limit(paper_db, monkeypatch):
    day = NOW.astimezone(SHANGHAI).date()
    previous = sorted(
        day - timedelta(days=offset)
        for offset in range(1, 31)
        if (day - timedelta(days=offset)).weekday() < 5
    )
    assert len(previous) >= 6
    second_day = "sh.600000"
    fifth_day = "sh.600001"
    sixth_day = "sh.600002"
    for code, listed_on in (
        (second_day, previous[-1]),
        (fifth_day, previous[-5]),
        (sixth_day, previous[-6]),
    ):
        _seed_market(paper_db, code, NOW, listed_on=listed_on.isoformat())
    assert open_sessions(
        paper_db, "sh", day - timedelta(days=30), day - timedelta(days=1)
    ) == previous
    facts = _fetch(
        paper_db,
        monkeypatch,
        [
            _row(second_day, "2026-11-17T09:30:10+08:00"),
            _row(fifth_day, "2026-11-17T09:30:10+08:00"),
            _row(sixth_day, "2026-11-17T09:30:10+08:00"),
        ],
    )
    assert second_day not in facts.rules
    assert fifth_day not in facts.rules
    assert sixth_day in facts.rules
    assert facts.rules[sixth_day].verified is True


def test_delisting_arrangement_has_no_rules(paper_db, monkeypatch):
    named = "sh.600000"
    scheduled = "sh.600001"
    status_flagged = "sh.600002"
    _seed_market(paper_db, named, NOW, name="某某退")
    _seed_market(paper_db, scheduled, NOW, delisted_on="2026-12-01")
    _seed_market(paper_db, status_flagged, NOW, status="delisting_arrangement")
    facts = _fetch(
        paper_db,
        monkeypatch,
        [
            _row(named, "2026-11-17T09:30:10+08:00"),
            _row(scheduled, "2026-11-17T09:30:10+08:00"),
            _row(status_flagged, "2026-11-17T09:30:10+08:00"),
        ],
    )
    assert named not in facts.rules
    assert scheduled not in facts.rules
    assert status_flagged not in facts.rules


def test_company_action_bundle_is_missing_without_sync_evidence(paper_db, monkeypatch):
    code = "sh.600000"
    _seed_market(paper_db, code, NOW)
    facts = _fetch(paper_db, monkeypatch, [_row(code, "2026-11-17T09:30:10+08:00")])

    assert facts.actions.missing == frozenset({code})
    assert facts.actions.verified_empty == frozenset()
    assert facts.actions.covered == frozenset()
    assert facts.actions.terms == ()
    assert facts.actions.synced_at is None
    assert any(
        reason.startswith("corporate_action_sync_failed:")
        for reason in facts.actions.unresolved_reasons
    )


def test_trading_session_boundaries(paper_db, monkeypatch):
    def at(hour, minute, second):
        return datetime(2026, 11, 17, hour, minute, second, tzinfo=SHANGHAI)

    assert is_continuous_trading(at(9, 29, 59)) is False
    assert is_continuous_trading(at(9, 30, 0)) is True
    assert is_continuous_trading(at(11, 29, 59)) is True
    assert is_continuous_trading(at(11, 30, 0)) is False
    assert is_continuous_trading(at(12, 59, 59)) is False
    assert is_continuous_trading(at(13, 0, 0)) is True
    assert is_continuous_trading(at(14, 56, 59)) is True
    assert is_continuous_trading(at(14, 57, 0)) is False
    assert is_continuous_trading(at(15, 0, 0)) is False

    # A calendar holiday and an unknown calendar day never become verified
    # trading rules, even though a quote exists.
    holiday, unknown = "sh.600000", "sz.000001"
    _seed_market(paper_db, holiday, NOW, calendar_open=False)
    _seed_market(paper_db, unknown, NOW, calendar_row=False)
    facts = _fetch(
        paper_db,
        monkeypatch,
        [
            _row(holiday, "2026-11-17T09:30:10+08:00"),
            _row(unknown, "2026-11-17T09:30:10+08:00"),
        ],
    )
    assert holiday in facts.quotes and unknown in facts.quotes
    assert holiday not in facts.rules
    assert unknown not in facts.rules


def test_unknown_security_status_and_unsupported_board_are_not_verified(
    paper_db, monkeypatch
):
    unknown_status = "sh.600000"
    chinext = "sz.300001"
    _seed_market(paper_db, unknown_status, NOW, status_row=False)
    _seed_market(paper_db, chinext, NOW)
    facts = _fetch(
        paper_db,
        monkeypatch,
        [
            _row(unknown_status, "2026-11-17T09:30:10+08:00"),
            _row(chinext, "2026-11-17T09:30:10+08:00"),
        ],
    )
    assert unknown_status not in facts.rules
    assert chinext not in facts.rules


@pytest.mark.parametrize(
    "status, stale, provider",
    [
        ("empty", False, "tencent"),
        ("unavailable", False, "tencent"),
        ("ok", True, "tencent"),
        ("ok", False, "mootdx"),
    ],
    ids=["empty", "unavailable", "stale", "wrong-provider"],
)
def test_only_current_fresh_tencent_envelopes_become_quotes(
    paper_db, monkeypatch, status, stale, provider
):
    code = "sh.600000"
    _seed_market(paper_db, code, NOW)
    facts = _fetch(
        paper_db,
        monkeypatch,
        [_row(code, "2026-11-17T09:30:10+08:00")],
        status=status,
        stale=stale,
        provider=provider,
    )
    assert facts.quotes == {}


def _rules(**overrides) -> SecurityRules:
    values = {
        "stock_code": "sh.600000",
        "trade_date": date(2026, 11, 17),
        "board": "main_board",
        "ordinary_equity": True,
        "suspended": False,
        "tick_size": Decimal("0.01"),
        "limit_up": Decimal("11.0000"),
        "limit_down": Decimal("9.0000"),
    }
    values.update(overrides)
    return SecurityRules(**values)


def test_verified_rules_require_evidence_versions():
    with pytest.raises(ValueError, match="evidence versions"):
        _rules(verified=True)
    with pytest.raises(ValueError, match="evidence versions"):
        _rules(verified=True, calendar_evidence_version="calendar-v1")
    with pytest.raises(ValueError, match="evidence versions"):
        _rules(verified=True, security_status_version="status-v1")

    verified = _rules(
        verified=True,
        calendar_evidence_version="calendar-v1",
        security_status_version="status-v1",
    )
    assert verified.verified is True

    unverified = _rules(verified=False)
    assert unverified.verified is False


def test_verified_rules_reject_missing_price_limits_or_tick():
    versions = {
        "verified": True,
        "calendar_evidence_version": "calendar-v1",
        "security_status_version": "status-v1",
    }
    with pytest.raises(ValueError):
        _rules(**versions, limit_up=Decimal("0.0000"))
    with pytest.raises(ValueError):
        _rules(**versions, limit_down=Decimal("0.0000"))
    with pytest.raises(ValueError):
        _rules(**versions, tick_size=Decimal("0.0000"))
    with pytest.raises(ValueError):
        _rules(**versions, limit_up=Decimal("Infinity"))
    with pytest.raises(ValueError):
        _rules(**versions, limit_up=Decimal("9.0000"), limit_down=Decimal("11.0000"))


def test_tencent_parser_preserves_raw_decimals_and_display_fields():
    from app.services import tencent_realtime

    payload = (
        'v_sz000001="51~平安银行~000001~11.54~11.31~11.30~123~1155837~837667'
        "~11.53~195~11.52~2908~11.51~2420~11.50~2916~11.49~634~11.54~8835"
        "~11.55~18653~11.56~9170~11.57~9099~11.58~13413~~20261029161500"
        '~0.23~2.03~11.55~11.29~11.54/123/2283899683~123~228390";'
    )
    row = tencent_realtime.parse_quotes(payload)["sz000001"]

    # Existing display contract stays untouched.
    assert row["close"] == 11.54
    assert row["prev_close"] == 11.31
    assert row["volume"] == 123
    assert row["market_at"] == "2026-10-29T16:15:00+08:00"

    # Execution fields are raw provider decimal text, never display floats.
    assert row["execution"]["last_price"] == "11.54"
    assert row["execution"]["previous_close"] == "11.31"
    assert row["execution"]["volume_lots"] == "123"
    assert row["execution"]["market_at"] == "20261029161500"


def test_realtime_service_preserves_per_quote_execution_metadata(
    paper_db, monkeypatch
):
    import time
    from collections import OrderedDict

    from app.agent_runtime.paper import evidence as evidence_module
    from app.config import settings as app_settings
    from app.services import tencent_realtime
    from app.services.cache import market_cache
    from app.services.realtime_service import RealtimeService

    monkeypatch.setattr(app_settings, "REALTIME_SNAPSHOT_PROVIDER", "tencent", raising=False)
    monkeypatch.setattr(RealtimeService, "_snapshot_cache", OrderedDict())
    monkeypatch.setattr(RealtimeService, "_snapshot_cache_bytes", 0)
    monkeypatch.setattr(market_cache, "redis_url", "")

    row = {
        "symbol": "000001",
        "close": 11.54,
        "market_at": "2026-11-17T09:30:05+08:00",
        "execution": {"last_price": "11.54", "previous_close": "11.31",
                      "volume_lots": "123", "market_at": "20261117093005"},
    }
    monkeypatch.setattr(
        tencent_realtime, "fetch_quotes", lambda symbols, **kwargs: [dict(row)]
    )

    service = RealtimeService()
    first = service.fetch_quotes(["000001"])
    first_received = first.received_at
    assert first.cache_age_ms == 0
    assert first_received is not None
    assert first.data[0]["close"] == 11.54
    assert first.data[0]["execution"]["last_price"] == "11.54"
    assert first.data[0]["execution_stale"] is False
    assert first.data[0]["execution_status"] == "ok"
    assert first.data[0]["execution_cache_age_ms"] == first.cache_age_ms
    # The Redis payload shape keeps the original reception timestamp.
    assert FetchResult(**first.to_dict()).received_at == first_received

    # Second call hits the L1 cache: reception time is unchanged and the age
    # marker reflects the elapsed cache time.
    key = next(iter(RealtimeService._snapshot_cache))
    cached, _, size = RealtimeService._snapshot_cache[key]
    RealtimeService._snapshot_cache[key] = (cached, time.time() - 2, size)
    second = service.fetch_quotes(["000001"])
    assert second.cache_age_ms >= 2000
    assert second.received_at == first_received
    assert second.data[0]["execution_cache_age_ms"] == second.cache_age_ms
    assert second.data[0]["execution_stale"] is False

    # An expired cache plus provider outage returns the stale fallback.  Each
    # row is marked stale and the original reception time is preserved.
    def unavailable(*args, **kwargs):
        raise TimeoutError("upstream timeout")

    monkeypatch.setattr(tencent_realtime, "fetch_quotes", unavailable)
    key = next(iter(RealtimeService._snapshot_cache))
    cached, _, size = RealtimeService._snapshot_cache[key]
    RealtimeService._snapshot_cache[key] = (cached, time.time() - 20, size)
    stale = service.fetch_quotes(["000001"])
    assert stale.stale is True
    assert stale.received_at == first_received
    assert stale.data[0]["execution_stale"] is True
    assert stale.data[0]["execution_cache_age_ms"] == stale.cache_age_ms

    # The stale envelope never becomes execution evidence.
    monkeypatch.setattr(
        evidence_module.realtime_service, "fetch_quotes", lambda symbols: stale
    )
    facts = load_execution_facts(paper_db, {"sz.000001"}, now=NOW)
    assert facts.quotes == {}


# ---------------------------------------------------------------------------
# Final review C1: entrypoints judge the facts *after* the provider returns
# ---------------------------------------------------------------------------


def _slow_provider_clock_case(paper_db, monkeypatch, *, code="sh.600000"):
    """A real facts load whose provider advance the injectable clock."""

    from app.agent_runtime.paper import evidence as evidence_module, service

    _seed_market(paper_db, code, NOW)
    # 09:30:27 Shanghai = NOW + 15 s; the slow provider returns at +20 s, so
    # the post-fetch judgement sees a fresh (5 s old) quote.
    row = _row(code, "2026-11-17T09:30:27+08:00", last="10.00", previous="10.00")
    result = FetchResult(
        status="ok",
        data=[row],
        provider="tencent",
        fetched_at=NOW.timestamp(),
        market_at=row["market_at"],
        stale=False,
    )
    clock = [NOW]

    def slow_fetch(symbols):
        clock[0] = NOW + timedelta(seconds=20)
        return result

    monkeypatch.setattr(evidence_module.realtime_service, "fetch_quotes", slow_fetch)
    monkeypatch.setattr(
        evidence_module,
        "load_corporate_action_bundle",
        lambda db, codes, *, now: CorporateActionBundle(
            verified_empty=frozenset(codes), covered=frozenset(codes)
        ),
    )
    paper_db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("1000000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
            paused=False,
            revision=0,
            ledger_seq=0,
            risk_settings_version=0,
            ledger_start_at=naive_utc(NOW - timedelta(days=30)),
        )
    )
    paper_db.commit()
    from app.agent_runtime.paper.risk_settings import save_risk_setting

    save_risk_setting(
        paper_db,
        code,
        Decimal("0.0500"),
        expected_version=0,
        actor="setter",
        now=NOW,
    )
    return service, clock


def test_slow_provider_entrypoints_judge_after_loading_facts(paper_db, monkeypatch):
    """Preview/confirm must use the post-fetch clock, not the pre-fetch now."""

    service, clock = _slow_provider_clock_case(paper_db, monkeypatch)
    clock_now = lambda: clock[0]  # noqa: E731 - deterministic injected clock
    intent = OrderIntent("sh.600000", "buy", 100, Decimal("10.0000"))

    preview = service.preview_manual_order(
        paper_db, intent, actor="alice", clock=clock_now
    )
    assert preview.risk["allowed"] is True, preview.risk
    assert preview.expires_at == clock[0] + timedelta(seconds=30)

    check = (
        paper_db.query(PaperRiskCheck)
        .filter(PaperRiskCheck.stage == "preview")
        .one()
    )
    observed_at = datetime.fromisoformat(check.input_json["observed_at"])
    assert observed_at == NOW + timedelta(seconds=20)
    assert observed_at <= clock[0]

    confirmed = service.confirm_manual_order(
        paper_db,
        intent,
        preview_id=preview.preview_id,
        idempotency_key="slow-provider-1",
        actor="alice",
        clock=clock_now,
    )
    assert confirmed.status == "open"
    activation = (
        paper_db.query(PaperRiskCheck)
        .filter(PaperRiskCheck.stage == "activation")
        .one()
    )
    assert datetime.fromisoformat(activation.input_json["observed_at"]) <= clock[0]
