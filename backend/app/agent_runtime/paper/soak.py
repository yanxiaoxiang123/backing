"""The single background paper engine (design 11).

The process that wins :func:`paper.control.paper_runner_leader` polls; every
other process is a follower and never fetches quotes or writes fills.  The
leader serializes its rounds (a slow round finishes before the next starts) and
dispatches by account mode:

* ``daily_open`` keeps the historical 60-second matching cadence;
* ``intraday_snapshot`` targets the three-second snapshot cadence.

``run_once`` executes exactly one leader round (recovery on the first round,
then one engine cycle) and is the deterministic entry used by tests.  The
lifecycle (``start``/``stop``/``running``) and the ``interval_s`` attribute
remain the legacy contract used by ``main.py`` and existing tests.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, time, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")
MARKET_CLOSE = time(15, 0)


class PaperSoakRunner:
    """Background engine loop (daemon thread; interval configurable)."""

    def __init__(
        self,
        interval_s: float = 60.0,
        enabled: bool = True,
        *,
        intraday_interval_s: float = 3.0,
        session_factory: Callable[[], Any] | None = None,
        clock: Callable[[], datetime] | None = None,
        facts_loader: Callable[..., Any] | None = None,
        matching_cycle: Callable[..., Any] | None = None,
    ):
        self.interval_s = max(float(interval_s), 0.01)
        self.intraday_interval_s = max(float(intraday_interval_s), 0.01)
        self.enabled = enabled
        self.session_factory = session_factory
        self.clock = clock
        self.facts_loader = facts_loader
        self.matching_cycle = matching_cycle
        self.last_summary: dict[str, Any] | None = None
        self.last_mode: str | None = None
        self._recovered = False
        self._baseline_epoch: int | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_guard = threading.Lock()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        self._recovered = False
        self._baseline_epoch = None
        self._thread = threading.Thread(
            target=self._loop, name="paper-soak", daemon=True
        )
        self._thread.start()
        logger.info(
            "paper engine runner started (daily=%ss intraday=%ss)",
            self.interval_s,
            self.intraday_interval_s,
        )

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # -- public deterministic round ----------------------------------------

    def run_once(self) -> dict[str, Any]:
        """Elect for one round; return ``{"leader": False}`` for a follower."""

        from app.agent_runtime.paper.control import paper_runner_leader

        with self._run_guard:
            factory = self._factory()
            lock_db = factory()
            try:
                with paper_runner_leader(lock_db) as leader:
                    if not leader:
                        return {"leader": False}
                    cycle_db = factory()
                    try:
                        outcome = self._run_cycle(cycle_db)
                    finally:
                        cycle_db.close()
                return {"leader": True, **outcome}
            finally:
                lock_db.close()

    # -- internals ----------------------------------------------------------

    def _factory(self) -> Callable[[], Any]:
        if self.session_factory is not None:
            return self.session_factory
        from app.config import SessionLocal

        return SessionLocal

    def _run_cycle(self, db) -> dict[str, Any]:
        from app.agent_runtime.paper import control

        # Pause/resume, mode enablement and recovery bump a persisted epoch so
        # a leader in another process forgets its in-process baselines too.
        epoch = control.current_baseline_epoch(db)
        if self._baseline_epoch is None or epoch != self._baseline_epoch:
            control.reset_quote_baselines()
            self._baseline_epoch = epoch
        recover = not self._recovered
        base_loader = self.facts_loader
        captured: dict[str, Any] = {}

        def loader(session, codes, *, now):
            if base_loader is not None:
                facts = base_loader(session, codes, now=now)
            else:
                from app.agent_runtime.paper.evidence import load_execution_facts

                facts = load_execution_facts(
                    session, codes, now=now, clock=self.clock
                )
            captured["facts"] = facts
            return facts

        outcome = control.run_paper_engine_cycle(
            db,
            clock=self.clock,
            facts_loader=loader,
            matching_cycle=self.matching_cycle,
            recover=recover,
        )
        if outcome.get("mode") == "intraday_snapshot":
            self._record_equity(db, captured.get("facts"))
        elif outcome.get("mode") == "daily_open" and not outcome.get("error"):
            self._record_equity(db, None, closes_only=True)
        if recover:
            self._recovered = True
            # Recovery itself starts a new baseline generation; adopt it so
            # the cycle that just established the baseline is not reset.
            self._baseline_epoch = control.current_baseline_epoch(db)
        self.last_summary = outcome
        self.last_mode = outcome.get("mode")
        return outcome

    def _record_equity(self, db, facts: Any, *, closes_only: bool = False) -> None:
        """Best-effort five-minute observation; never breaks the engine loop.

        The close point is used from 15:00 Shanghai onward and can only be
        complete when the verifiable same-day daily close already exists.
        """

        if facts is None and not closes_only:
            return
        from app.agent_runtime.paper.queries import record_equity_snapshot
        from app.agent_runtime.paper.valuation import (
            bucket_bounds,
            verified_session,
            verified_trading_day,
        )
        from app.models.paper_trading import PaperEquitySnapshot

        now = (
            self.clock()
            if self.clock is not None
            else datetime.now(timezone.utc)
        )
        try:
            kind = (
                "close"
                if now.astimezone(SHANGHAI).time() >= MARKET_CLOSE
                else "intraday"
            )
            if closes_only and kind != "close":
                return
            # Only verified sessions produce observations.  Intraday points
            # require a verified trading day inside continuous trading; close
            # points require a verified trading day (a missing same-day close
            # is stored as an explicitly unverified observation).
            if kind == "intraday":
                allowed, reason = verified_session(
                    db, now=now
                )
            else:
                allowed, reason = verified_trading_day(
                    db, now=now
                )
            if not allowed:
                logger.debug("paper equity observation skipped: %s", reason)
                return
            # Live sampling is once per five-minute bucket.  The recorder
            # itself still appends explicit historical revisions.
            start, end = bucket_bounds(now)
            existing = (
                db.query(PaperEquitySnapshot.id)
                .filter(
                    PaperEquitySnapshot.account_id == "default",
                    PaperEquitySnapshot.kind
                    == ("intraday" if kind == "intraday" else "daily_close"),
                    PaperEquitySnapshot.observed_at >= start,
                    PaperEquitySnapshot.observed_at < end,
                )
                .first()
            )
            if existing is not None:
                return
            record_equity_snapshot(db, facts=facts, kind=kind, now=now)
            db.commit()
        except Exception:  # valuation observations must not stop matching
            db.rollback()
            logger.exception("paper equity observation failed")

    def _interval_for(self, _db=None) -> float:
        """Read the current mode through a short, fresh session.

        The long-lived leader session can keep an identity-map copy of the
        account.  A mode switch performed by the API in another process must
        be visible on the very next round, so never answer from that cache.
        """

        from app.models.paper_trading import PaperAccount

        factory = self._factory()
        db = factory()
        try:
            db.expire_all()
            db.rollback()
            account = (
                db.query(PaperAccount)
                .filter(PaperAccount.account_id == "default")
                .one_or_none()
            )
            if account is not None and account.execution_mode == "intraday_snapshot":
                return self.intraday_interval_s
            return self.interval_s
        finally:
            db.close()

    def _record_failure(self, error: BaseException) -> None:
        """Persist an anomaly; a broken health write must not kill the loop."""

        from app.agent_runtime.paper.control import record_engine_error

        try:
            db = self._factory()()
            try:
                now = self.clock() if self.clock is not None else datetime.now(
                    timezone.utc
                )
                record_engine_error(db, error=error, now=now)
            finally:
                db.close()
        except Exception:  # pragma: no cover - diagnostic path
            logger.exception("paper engine health record failed")

    def _loop(self) -> None:
        """Hold leadership for the process lifetime; followers retry cheaply.

        Election, interval lookup and cycle execution are each guarded: a
        transient DB/lock-file error is recorded and retried after a short
        backoff, and only ``stop()`` ends the thread.
        """

        from app.agent_runtime.paper.control import paper_runner_leader

        factory = self._factory()
        lock_db = None
        leader_ctx = None
        leader = False
        try:
            while not self._stop.is_set():
                try:
                    if not leader:
                        if self._stop.wait(self.intraday_interval_s):
                            break
                        lock_db = factory()
                        leader_ctx = paper_runner_leader(lock_db)
                        try:
                            leader = leader_ctx.__enter__()
                        except Exception:
                            try:
                                leader_ctx.__exit__(None, None, None)
                            except Exception:  # pragma: no cover - cleanup path
                                pass
                            leader_ctx = None
                            lock_db.close()
                            lock_db = None
                            raise
                        if not leader:
                            leader_ctx.__exit__(None, None, None)
                            leader_ctx = None
                            lock_db.close()
                            lock_db = None
                            continue
                        logger.info("paper engine runner is the polling leader")

                    interval = self._interval_for(lock_db)
                    if self._stop.wait(interval):
                        break
                    cycle_db = factory()
                    try:
                        with self._run_guard:
                            outcome = self._run_cycle(cycle_db)
                        self.last_summary = outcome
                        self.last_mode = outcome.get("mode")
                    except Exception as exc:
                        logger.exception("paper engine cycle failed")
                        self._record_failure(exc)
                    finally:
                        cycle_db.close()
                except Exception as exc:
                    logger.exception("paper engine loop iteration failed")
                    self._record_failure(exc)
                    if self._stop.wait(self.intraday_interval_s):
                        break
        finally:
            if leader_ctx is not None:
                leader_ctx.__exit__(None, None, None)
            if lock_db is not None:
                lock_db.close()
