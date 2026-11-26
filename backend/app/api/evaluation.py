"""Evaluation endpoint: how often the drafts actually get used.

One read-only route, per account, with a window. It answers a different
question from ``/api/usage``: that one counts what the system spent, this one
counts whether the spending produced anything the user kept.

Ownership follows every other route — the caller names its account and sees
only that account's dispositions.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import evaluation
from app.db import get_session

router = APIRouter(prefix="/api/evaluation", tags=["evaluation"])


@router.get("/replies")
def reply_quality(
    user_id: int,
    days: int = Query(default=30, ge=1, le=365),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Disposition counts and rates for this account's drafted replies.

    ``sample`` says how much the rates can carry: ``none`` (nothing reviewed),
    ``insufficient`` (fewer than ``min_sample``), ``ok``. A caller should print
    the rates differently in each case rather than showing "100%" over two
    drafts.
    """
    metrics = evaluation.reply_metrics(session, user_id, days)
    return {"user_id": user_id, **metrics}