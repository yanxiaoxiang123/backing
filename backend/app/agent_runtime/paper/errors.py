"""Stable paper-ledger application errors.

Reason codes are part of the API/tool contract; later tasks raise these instead
of inventing ad-hoc messages.
"""

from __future__ import annotations

from fastapi import status

from app.exceptions import AppError


class PaperLedgerError(AppError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Paper ledger operation rejected"
    error_code = "paper_ledger_error"


class PaperModeConflict(PaperLedgerError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Paper execution mode conflicts with the request"
    error_code = "paper_mode_conflict"


class PaperPaused(PaperLedgerError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Paper account is paused"
    error_code = "paper_paused"


class PaperIdempotencyConflict(PaperLedgerError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Idempotency key was already used for different economic parameters"
    error_code = "paper_idempotency_conflict"


class PaperLedgerBusy(PaperLedgerError):
    """The account mutation lock is held by another thread/process."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Paper ledger is being updated; retry"
    error_code = "paper_ledger_busy"
    retryable = True


class PaperEvidenceUnavailable(PaperLedgerError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    detail = "Required execution evidence is unavailable"
    error_code = "paper_evidence_unavailable"
    retryable = True


class PaperCorporateActionUnresolved(PaperLedgerError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Corporate action accounting is unresolved"
    error_code = "corporate_action_unresolved"


class PaperHistoricalCompanyActionsRequired(PaperCorporateActionUnresolved):
    """First intraday enablement found company actions older than the ledger.

    Legacy accounting never credited them.  They are never backfilled
    silently: the caller must acknowledge the exact exclusion list, which is
    then persisted in ``engine_status_json`` for audit.
    """

    status_code = status.HTTP_409_CONFLICT
    detail = "Historical company actions require explicit acknowledgment"
    error_code = "historical_company_actions_required"

    def __init__(self, actions: list[dict[str, object]]) -> None:
        super().__init__(
            detail=(
                "Historical company actions predate the intraday ledger start; "
                "acknowledge that they will not be settled"
            ),
            extra={"historical_company_actions": actions},
        )


class PaperOrderNotExecutable(PaperLedgerError):
    status_code = status.HTTP_409_CONFLICT
    detail = "Paper order is not executable in its current state"
    error_code = "paper_order_not_executable"


class PaperOrderNotFound(PaperOrderNotExecutable):
    """Missing object or a Run trying to address another Run's/manual order."""

    status_code = status.HTTP_404_NOT_FOUND
    detail = "Paper order or approval not found"
    error_code = "paper_not_found"


class PaperRiskSettingsInvalid(PaperLedgerError):
    """The requested account-wide risk assumption is outside (0, 1]."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    detail = "Paper risk setting is invalid"
    error_code = "risk_settings_invalid"


class PaperRiskSettingsConflict(PaperLedgerError):
    """Optimistic concurrency failed: the page used a stale version."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Paper risk settings changed since this version was read"
    error_code = "risk_settings_version_conflict"


class PaperRiskSettingsLocked(PaperLedgerError):
    """An activated order still relies on the current risk assumption."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Paper risk settings cannot change while an order is active"
    error_code = "risk_settings_locked"


class PaperRiskSettingsMismatch(PaperLedgerError):
    """A requested stop disagrees with the saved account-wide assumption."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Requested stop-loss distance does not match saved risk settings"
    error_code = "risk_settings_mismatch"


class PaperRiskSettingsChanged(PaperLedgerError):
    """A preview/proposal/approval bound to an older settings version."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Paper risk settings changed; re-assess before continuing"
    error_code = "risk_settings_changed"


class PaperIntradayRiskEvidenceInvalid(PaperLedgerError):
    """A risk artifact is not the independent intraday engine's evidence."""

    status_code = status.HTTP_409_CONFLICT
    detail = "Intraday paper risk evidence is invalid"
    error_code = "paper_risk_evidence_invalid"


class PaperIntradayModeIncompatible(PaperLedgerError):
    """A legacy projection cannot represent the account's complete assets.

    The old account/attribution shapes carry cash and listed quantities only;
    receivables, pending bonus shares and incomplete valuations would silently
    disappear.  Callers are redirected to ``GET /api/v1/paper/summary`` instead.
    """

    status_code = status.HTTP_409_CONFLICT
    detail = (
        "The legacy paper projection cannot represent this account; "
        "use GET /api/v1/paper/summary"
    )
    error_code = "intraday_mode_incompatible"


class PaperFilterInvalid(PaperLedgerError):
    """A filter was supplied for a resource that cannot honour it.

    Silently binding (or ignoring) an order-level ``source``/``mode`` filter on
    account-level equity or company-action records would let a caller believe
    the page was filtered when it was not.
    """

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    detail = "Filter is not supported by this paper resource"
    error_code = "invalid_filter"


class PaperRecordCursorInvalid(PaperLedgerError):
    """A record cursor is malformed or belongs to another filter/resource."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    detail = "Paper record cursor is invalid for this query"
    error_code = "invalid_cursor"


__all__ = [
    "PaperIntradayModeIncompatible",
    "PaperRecordCursorInvalid",
    "PaperCorporateActionUnresolved",
    "PaperEvidenceUnavailable",
    "PaperFilterInvalid",
    "PaperHistoricalCompanyActionsRequired",
    "PaperIdempotencyConflict",
    "PaperIntradayRiskEvidenceInvalid",
    "PaperLedgerBusy",
    "PaperLedgerError",
    "PaperModeConflict",
    "PaperOrderNotFound",
    "PaperOrderNotExecutable",
    "PaperPaused",
    "PaperRiskSettingsChanged",
    "PaperRiskSettingsConflict",
    "PaperRiskSettingsInvalid",
    "PaperRiskSettingsLocked",
    "PaperRiskSettingsMismatch",
]
