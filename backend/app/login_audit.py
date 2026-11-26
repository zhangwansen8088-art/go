"""The one place a login attempt is written down.

Kept out of the auth endpoint so the "no password ever reaches a row" rule has
a single implementation to audit: :func:`record` takes only the outcome and
what the request said about itself, and there is nothing else it could be
handed.

A failed write is swallowed. Losing an audit row is bad; failing a sign-in
because the audit insert failed is worse, and the operator's monitoring already
watches for errors.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.models.login_attempt import MAX_USER_AGENT, LoginAttempt

logger = logging.getLogger(__name__)


def record(
    session: Session,
    *,
    user_id: int | None,
    email: str,
    success: bool,
    ip: str | None,
    user_agent: str | None,
) -> None:
    """Write one attempt. Does not commit; the caller owns the transaction.

    ``user_id`` is ``None`` when the address matched no account — the submitted
    ``email`` is still what makes a spray against real addresses visible.
    """
    try:
        session.add(
            LoginAttempt(
                user_id=user_id,
                email=email[:320],
                success=success,
                ip=(ip or "")[:64] or None,
                user_agent=(user_agent or "")[:MAX_USER_AGENT] or None,
            )
        )
        session.flush()
    except Exception:
        # Swallowed on purpose: see the module docstring.
        logger.exception("failed to record a sign-in attempt; sign-in continues")