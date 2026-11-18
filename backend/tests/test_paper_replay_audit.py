"""Script-level contract for ``scripts/paper_replay_audit.py``.

The audit script is an operational gate: any evidence it cannot read must fail
the run (non-zero exit), and a daily order that is approved but not yet filled
is in flight, not a broken lifecycle.
"""

from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    path = ROOT / "scripts" / "paper_replay_audit.py"
    spec = importlib.util.spec_from_file_location(
        "paper_replay_audit_under_test", path
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _database(tmp_path):
    from app.config import Base
    from app.models.paper_trading import PaperAccount

    path = tmp_path / "audit.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)()
    session.add(
        PaperAccount(
            account_id="default",
            cash=Decimal("1000000.0000"),
            initial_cash=Decimal("1000000.0000"),
            ledger_seq=0,
            revision=0,
        )
    )
    session.commit()
    return engine, session, f"sqlite:///{path}"


def test_clean_ledger_exits_zero(tmp_path, capsys):
    script = _load_script()
    engine, session, url = _database(tmp_path)
    try:
        assert script.main(["--database-url", url]) == 0
    finally:
        session.close()
        engine.dispose()


def test_unreadable_account_facts_fail_the_audit(tmp_path, capsys, monkeypatch):
    script = _load_script()
    engine, session, url = _database(tmp_path)

    def exploding_facts(_db, *, now):
        raise RuntimeError("account facts unavailable")

    monkeypatch.setattr(script, "read_account_facts", exploding_facts)
    try:
        assert script.main(["--database-url", url]) == 1
    finally:
        session.close()
        engine.dispose()
    assert "账户事实读取失败" in capsys.readouterr().out


def test_approved_daily_order_is_in_flight_not_broken(tmp_path):
    script = _load_script()
    from app.models.paper_trading import PaperOrder, PaperOrderEvent

    engine, session, _url = _database(tmp_path)
    try:
        session.add(
            PaperOrder(
                order_id="daily-approved",
                run_id=None,
                source="manual",
                execution_mode="daily_open",
                order_type="limit",
                stock_code="sh.600000",
                side="buy",
                quantity=100,
                limit_price=Decimal("10.0000"),
                status="approved",
                target_trade_date="2026-11-18",
            )
        )
        session.add_all(
            [
                PaperOrderEvent(
                    order_id="daily-approved", seq=1, event_type="proposed"
                ),
                PaperOrderEvent(
                    order_id="daily-approved", seq=2, event_type="approved"
                ),
            ]
        )
        session.commit()

        assert "approved" in script.IN_FLIGHT_EVENTS
        ok, broken = script._lifecycle_chains(session)
        assert ok is True, broken
    finally:
        session.close()
        engine.dispose()
