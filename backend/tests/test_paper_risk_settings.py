"""Versioned account-wide security risk settings.

Design 7.1: one stop distance per account + security, appended with an
account-wide version, compare-and-set on save, blocked while an order is
active, and never implicitly written by a trade.
"""

import threading
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy.orm import sessionmaker

from app.agent_runtime.paper.errors import (
    PaperOrderNotExecutable,
    PaperRiskSettingsConflict,
    PaperRiskSettingsInvalid,
    PaperRiskSettingsLocked,
)
from app.agent_runtime.paper.risk_settings import get_risk_settings, save_risk_setting
from app.models.agent_runtime import AgentRun  # noqa: F401 - registers FK target
from app.models.paper_trading import PaperAccount, PaperOrder, PaperRiskSettings
from app.services.market_data import naive_utc

CODE = "sh.600000"
OTHER = "sh.600001"
NOW = datetime(2026, 11, 17, 1, 30, tzinfo=timezone.utc)


def _account(db) -> PaperAccount:
    row = PaperAccount(
        account_id="default",
        cash=Decimal("1000000.0000"),
        initial_cash=Decimal("1000000.0000"),
        execution_mode="intraday_snapshot",
        revision=0,
        ledger_seq=0,
        risk_settings_version=0,
    )
    db.add(row)
    db.commit()
    return row


def test_settings_cas_and_account_wide_version(paper_db):
    db = paper_db
    account = _account(db)

    first = save_risk_setting(
        db, CODE, Decimal("0.05"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    assert first.version == 1
    assert first.stops == {CODE: Decimal("0.0500")}
    assert account.risk_settings_version == 1
    assert account.revision == 1
    rows = db.query(PaperRiskSettings).order_by(PaperRiskSettings.version).all()
    assert len(rows) == 1
    assert rows[0].authenticated_by == "alice"
    assert rows[0].stop_loss_pct == Decimal("0.0500")
    assert rows[0].effective_at == naive_utc(NOW)

    with pytest.raises(PaperRiskSettingsConflict) as conflict:
        save_risk_setting(
            db, CODE, Decimal("0.08"), expected_version=0, actor="bob", now=NOW
        )
    assert conflict.value.error_code == "risk_settings_version_conflict"
    unchanged = get_risk_settings(db)
    assert unchanged.version == 1
    assert unchanged.stops == {CODE: Decimal("0.0500")}
    assert db.query(PaperRiskSettings).count() == 1
    assert account.revision == 1

    second = save_risk_setting(
        db, OTHER, Decimal("0.10"), expected_version=1, actor="alice", now=NOW
    )
    db.commit()
    assert second.version == 2
    assert second.stops == {
        CODE: Decimal("0.0500"),
        OTHER: Decimal("0.1000"),
    }
    assert account.revision == 2

    third = save_risk_setting(
        db, CODE, Decimal("0.07"), expected_version=2, actor="carol", now=NOW
    )
    db.commit()
    assert third.version == 3
    assert third.stops == {
        CODE: Decimal("0.0700"),
        OTHER: Decimal("0.1000"),
    }
    # Append-only history: the old value stays available for audit.
    code_rows = (
        db.query(PaperRiskSettings)
        .filter(PaperRiskSettings.stock_code == CODE)
        .order_by(PaperRiskSettings.version)
        .all()
    )
    assert [(row.version, row.stop_loss_pct) for row in code_rows] == [
        (1, Decimal("0.0500")),
        (3, Decimal("0.0700")),
    ]
    assert [row.authenticated_by for row in code_rows] == ["alice", "carol"]


def test_stop_range_is_exclusive_of_zero_and_inclusive_of_one(paper_db):
    db = paper_db
    _account(db)

    allowed = save_risk_setting(
        db, CODE, Decimal("1.0000"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    assert allowed.stops[CODE] == Decimal("1.0000")

    for invalid in (Decimal("0"), Decimal("-0.0100"), Decimal("1.0001")):
        with pytest.raises(PaperRiskSettingsInvalid) as error:
            save_risk_setting(
                db,
                CODE,
                invalid,
                expected_version=allowed.version,
                actor="alice",
                now=NOW,
            )
        assert error.value.error_code == "risk_settings_invalid"
    with pytest.raises(PaperRiskSettingsInvalid):
        save_risk_setting(
            db,
            CODE,
            0.05,  # binary float at the execution boundary
            expected_version=allowed.version,
            actor="alice",
            now=NOW,
        )
    assert get_risk_settings(db).version == 1


def test_active_order_blocks_setting_change(paper_db):
    db = paper_db
    _account(db)
    snapshot = save_risk_setting(
        db, CODE, Decimal("0.05"), expected_version=0, actor="alice", now=NOW
    )
    db.commit()
    assert snapshot.version == 1

    order = PaperOrder(
        order_id="open-intraday",
        run_id=None,
        source="manual",
        execution_mode="intraday_snapshot",
        order_type="limit",
        stock_code=CODE,
        side="buy",
        quantity=100,
        limit_price=Decimal("10.0000"),
        status="open",
    )
    db.add(order)
    db.commit()
    with pytest.raises(PaperRiskSettingsLocked) as locked:
        save_risk_setting(
            db, CODE, Decimal("0.08"), expected_version=1, actor="alice", now=NOW
        )
    assert locked.value.error_code == "risk_settings_locked"
    assert get_risk_settings(db).stops[CODE] == Decimal("0.0500")

    # Legacy daily approved orders are still an active risk assumption.
    order.execution_mode = "daily_open"
    order.status = "approved"
    db.commit()
    with pytest.raises(PaperRiskSettingsLocked):
        save_risk_setting(
            db, CODE, Decimal("0.08"), expected_version=1, actor="alice", now=NOW
        )

    # A merely pending proposal has not been activated; it does not lock the
    # account-wide assumption.
    order.status = "pending_approval"
    db.commit()
    updated = save_risk_setting(
        db, CODE, Decimal("0.06"), expected_version=1, actor="alice", now=NOW
    )
    db.commit()
    assert updated.version == 2
    assert updated.stops[CODE] == Decimal("0.0600")

    # Clearing a position never deletes the setting; it stays append-only.
    assert db.query(PaperRiskSettings).count() == 2


def test_concurrent_same_version_save_has_one_winner(paper_db):
    db = paper_db
    db.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("1000000.0000"),
            initial_cash=Decimal("1000000.0000"),
            execution_mode="intraday_snapshot",
        )
    )
    db.commit()

    barrier = threading.Barrier(2)
    results: list[tuple[str, object]] = []
    errors: list[BaseException] = []

    def attempt(stop: str) -> None:
        session = sessionmaker(bind=db.bind, autoflush=False)()
        try:
            barrier.wait(timeout=10)
            snapshot = save_risk_setting(
                session,
                CODE,
                Decimal(stop),
                expected_version=0,
                actor=f"actor-{stop}",
                now=NOW,
            )
            results.append(("ok", snapshot.stops[CODE]))
        except PaperRiskSettingsConflict as exc:
            results.append(("conflict", exc.error_code))
        except BaseException as exc:  # surface thread failures, never hide them
            errors.append(exc)
        finally:
            session.close()

    threads = [
        threading.Thread(target=attempt, args=("0.0500",)),
        threading.Thread(target=attempt, args=("0.0800",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    assert len(results) == 2
    assert [row[0] for row in results].count("ok") == 1
    assert [row[0] for row in results].count("conflict") == 1
    assert not any(thread.is_alive() for thread in threads)

    final = get_risk_settings(db)
    assert final.version == 1
    assert len(final.stops) == 1
    assert final.stops[CODE] in (Decimal("0.0500"), Decimal("0.0800"))
    assert db.query(PaperRiskSettings).count() == 1


def test_unknown_actor_and_missing_account_are_rejected(paper_db):
    db = paper_db
    with pytest.raises(PaperOrderNotExecutable) as exc:
        get_risk_settings(db)
    assert exc.value.status_code == 409
    assert exc.value.error_code == "paper_order_not_executable"
    assert exc.value.detail == "paper account is not initialized"

    with pytest.raises(PaperRiskSettingsInvalid):
        save_risk_setting(
            db, CODE, Decimal("0.05"), expected_version=0, actor="", now=NOW
        )
    with pytest.raises(PaperRiskSettingsInvalid):
        save_risk_setting(
            db,
            "not-a-stock-code",
            Decimal("0.05"),
            expected_version=0,
            actor="alice",
            now=NOW,
        )
    account = _account(db)
    with pytest.raises(PaperRiskSettingsInvalid):
        save_risk_setting(
            db, CODE, Decimal("0.05"), expected_version=0, actor="   ", now=NOW
        )
    assert get_risk_settings(db).version == 0
    assert account.risk_settings_version == 0
