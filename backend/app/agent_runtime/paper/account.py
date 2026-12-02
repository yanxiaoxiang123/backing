"""Read the default paper account in the caller's transaction."""

from sqlalchemy.orm import Session

from app.agent_runtime.paper.errors import PaperOrderNotExecutable
from app.models.paper_trading import PaperAccount

DEFAULT_ACCOUNT_ID = "default"


def load_account(db: Session) -> PaperAccount:
    account = (
        db.query(PaperAccount)
        .filter(PaperAccount.account_id == DEFAULT_ACCOUNT_ID)
        .one_or_none()
    )
    if account is None:
        raise PaperOrderNotExecutable("paper account is not initialized")
    return account
