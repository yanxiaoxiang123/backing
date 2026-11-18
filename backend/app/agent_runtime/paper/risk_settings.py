"""Authoritative account-wide security risk assumptions (design 7.1).

One stop-loss distance exists per account + security.  Rows are append-only:
saving writes a new version, the authenticated actor, the effective time and the
new value; the previous row keeps the old value.  The account's
``risk_settings_version`` is the single version shared by every security, so a
preview/proposal/approval can bind one integer and be invalidated atomically.

The public :func:`save_risk_setting` owns the cross-process account mutation
lock and its transaction: it commits on success and rolls back on failure.
Task 8 must call it directly and must **not** wrap it in another
``paper_mutation_lock`` or an outer transaction.  :func:`get_risk_settings` is
read-only.  Nothing here fetches a provider, and history is never deleted.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from app.agent_runtime.paper.contracts import RiskSettingsSnapshot
from app.agent_runtime.paper.errors import (
    PaperLedgerBusy,
    PaperOrderNotExecutable,
    PaperRiskSettingsConflict,
    PaperRiskSettingsInvalid,
    PaperRiskSettingsLocked,
)
from app.agent_runtime.paper.locking import PaperLockBusy, paper_mutation_lock
from app.agent_runtime.paper.money import money
from app.domain.stock_codes import normalize_stock_code
from app.models.paper_trading import PaperAccount, PaperOrder, PaperRiskSettings
from app.services.market_data import naive_utc

DEFAULT_ACCOUNT_ID = "default"
MIN_STOP_LOSS_PCT = Decimal("0.0001")
MAX_STOP_LOSS_PCT = Decimal("1.0000")
#: Only activated orders rely on the current assumption.  ``approved`` is the
#: legacy daily state that has already been authorized but not filled.
ACTIVE_ORDER_STATUSES = ("open", "approved")

__all__ = [
    "ACTIVE_ORDER_STATUSES",
    "DEFAULT_ACCOUNT_ID",
    "MAX_STOP_LOSS_PCT",
    "MIN_STOP_LOSS_PCT",
    "get_risk_settings",
    "save_risk_setting",
]


def _aware_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("risk-setting timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _load_account(db: Session) -> PaperAccount:
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        raise PaperOrderNotExecutable("paper account is not initialized")
    return account


def _normalise_stop(stop_loss_pct: Decimal) -> Decimal:
    """Validate the (0, 1] range without ever accepting binary floats."""
    if isinstance(stop_loss_pct, bool) or isinstance(stop_loss_pct, float):
        raise PaperRiskSettingsInvalid(
            "stop_loss_pct must be a Decimal; binary floats are not execution values"
        )
    if not isinstance(stop_loss_pct, Decimal):
        raise PaperRiskSettingsInvalid("stop_loss_pct must be a Decimal")
    if not stop_loss_pct.is_finite():
        raise PaperRiskSettingsInvalid("stop_loss_pct must be finite")
    value = money(stop_loss_pct)
    if value < MIN_STOP_LOSS_PCT or value > MAX_STOP_LOSS_PCT:
        raise PaperRiskSettingsInvalid(
            "stop_loss_pct must be greater than 0 and at most 1"
        )
    return value


def get_risk_settings(db: Session) -> RiskSettingsSnapshot:
    """Read the current account-wide version and latest stop per security.

    Rows are append-only, so the latest row by version for each security is the
    effective assumption.  A flat position never removes its row.
    """
    db.flush()
    account = _load_account(db)
    rows = (
        db.query(PaperRiskSettings)
        .filter(
            PaperRiskSettings.account_id == account.account_id,
            PaperRiskSettings.scope == "security",
            PaperRiskSettings.stock_code.is_not(None),
        )
        .order_by(PaperRiskSettings.version.asc(), PaperRiskSettings.id.asc())
        .all()
    )
    stops: dict[str, Decimal] = {}
    for row in rows:
        # Overwriting with the higher version keeps the latest value while the
        # older row remains available for audit.
        stops[row.stock_code] = money(row.stop_loss_pct)
    return RiskSettingsSnapshot(
        version=int(account.risk_settings_version or 0),
        stops=stops,
    )


def _save_risk_setting_locked(
    db: Session,
    stock_code: str,
    stop_loss_pct: Decimal,
    *,
    expected_version: int,
    actor: str,
    now: datetime,
) -> RiskSettingsSnapshot:
    """Append a new account-wide risk version using compare-and-set.

    The caller must already hold :func:`paper_mutation_lock`; this internal
    function never commits.  The account row is locked first; then the expected
    version and every ``open``/legacy ``approved`` order are checked in the same
    transaction.  The compare-and-set is also enforced as a conditional UPDATE,
    which keeps SQLite safe even though it ignores ``FOR UPDATE``.
    """
    if not isinstance(actor, str) or not actor.strip():
        raise PaperRiskSettingsInvalid("an authenticated actor is required")
    if len(actor) > 100:
        raise PaperRiskSettingsInvalid("actor is too long")
    if not isinstance(expected_version, int) or isinstance(expected_version, bool):
        raise PaperRiskSettingsInvalid("expected_version must be an integer")
    if expected_version < 0:
        raise PaperRiskSettingsInvalid("expected_version must not be negative")
    if not isinstance(stock_code, str) or not stock_code.strip():
        raise PaperRiskSettingsInvalid("stock_code is required")
    try:
        code = normalize_stock_code(stock_code)
    except ValueError as exc:
        raise PaperRiskSettingsInvalid(str(exc)) from exc
    value = _normalise_stop(stop_loss_pct)
    effective_at = naive_utc(_aware_utc(now))

    db.flush()
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .with_for_update()
        .one_or_none()
    )
    if account is None:
        raise PaperOrderNotExecutable("paper account is not initialized")

    current_version = int(account.risk_settings_version or 0)
    if expected_version != current_version:
        raise PaperRiskSettingsConflict(
            "expected settings version does not match the current account version"
        )

    active = (
        db.query(PaperOrder.order_id)
        .filter(PaperOrder.status.in_(ACTIVE_ORDER_STATUSES))
        .first()
    )
    if active is not None:
        raise PaperRiskSettingsLocked(
            "cancel active orders before changing the account-wide risk assumption"
        )

    next_version = current_version + 1
    # Conditional update: the database, not the ORM object, decides the winner.
    updated = (
        db.query(PaperAccount)
        .filter(
            PaperAccount.account_id == account.account_id,
            PaperAccount.risk_settings_version == current_version,
        )
        .update(
            {
                PaperAccount.risk_settings_version: next_version,
                PaperAccount.revision: PaperAccount.revision + 1,
            },
            synchronize_session="fetch",
        )
    )
    if updated != 1:
        raise PaperRiskSettingsConflict(
            "another writer changed the account risk settings version"
        )

    db.add(
        PaperRiskSettings(
            account_id=account.account_id,
            scope="security",
            stock_code=code,
            version=next_version,
            stop_loss_pct=value,
            authenticated_by=actor,
            effective_at=effective_at,
        )
    )
    db.flush()
    return get_risk_settings(db)


def save_risk_setting(
    db: Session,
    stock_code: str,
    stop_loss_pct: Decimal,
    *,
    expected_version: int,
    actor: str,
    now: datetime,
) -> RiskSettingsSnapshot:
    """Public economic entry: lock the account, save and commit atomically.

    ``paper_mutation_lock`` serializes this mutation across threads and
    processes (a file lock for SQLite, an advisory lock for PostgreSQL).  The
    active-order check and the conditional version update both happen inside
    that lock.  Success commits; any failure rolls back and re-raises.

    Callers must not nest this inside another ``paper_mutation_lock`` or an
    outer transaction: this entry owns both.  Task 8's REST/tool boundary calls
    it directly.
    """
    try:
        with paper_mutation_lock(db):
            try:
                snapshot = _save_risk_setting_locked(
                    db,
                    stock_code,
                    stop_loss_pct,
                    expected_version=expected_version,
                    actor=actor,
                    now=now,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
    except PaperLockBusy as exc:
        # Contention is retryable state, never an internal error.
        raise PaperLedgerBusy() from exc
    return snapshot
