"""Export one account's data as a single JSON document.

The scope is "everything that belongs to this account": its sources, messages,
their analyses and reply candidates, feedback, memory proposals and approved
memories, persona versions with their claims/evidence/conflicts, and model
call records. Tasks and the outbox are machinery, not data.

Every query is filtered through ``user_id`` (directly, or through the parent
row for child tables), so one account can never reach another's rows.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.model_call import ModelCall
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.models.source import DataSource
from app.models.user import User

router = APIRouter(prefix="/api", tags=["export"])


def _row(obj: Any) -> dict[str, Any]:
    """Every mapped column of ``obj``, with the types JSON can carry."""
    out: dict[str, Any] = {}
    for attr in inspect(obj).mapper.column_attrs:
        value = getattr(obj, attr.key)
        if isinstance(value, (datetime, date)):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = float(value)
        out[attr.key] = value
    return out


@router.get("/export")
def export_account(
    request: Request, session: Session = Depends(get_session)
) -> dict[str, Any]:
    """The signed-in account's own data; the client saves it as a file."""
    user_id = auth.require_user(request)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="not signed in")

    tables: dict[str, list[dict[str, Any]]] = {}

    def direct(name: str, model: Any) -> None:
        rows = session.execute(
            select(model).where(model.user_id == user_id).order_by(model.id)
        ).scalars()
        tables[name] = [_row(row) for row in rows]

    def via_event(name: str, model: Any) -> None:
        rows = session.execute(
            select(model)
            .join(Event, model.event_id == Event.id)
            .where(Event.user_id == user_id)
            .order_by(model.id)
        ).scalars()
        tables[name] = [_row(row) for row in rows]

    def via_version(name: str, model: Any) -> None:
        rows = session.execute(
            select(model)
            .join(PersonaVersion, model.version_id == PersonaVersion.id)
            .where(PersonaVersion.user_id == user_id)
            .order_by(model.id)
        ).scalars()
        tables[name] = [_row(row) for row in rows]

    direct("data_sources", DataSource)
    direct("events", Event)
    via_event("event_analysis", EventAnalysis)
    via_event("reply_candidates", ReplyCandidate)
    via_event("reply_feedback", ReplyFeedback)
    direct("memory_proposals", MemoryProposal)
    direct("memories", Memory)
    direct("persona_versions", PersonaVersion)
    via_version("persona_claims", PersonaClaim)
    via_version("persona_conflicts", PersonaConflict)
    tables["persona_claim_evidence"] = [
        _row(row)
        for row in session.execute(
            select(PersonaClaimEvidence)
            .join(PersonaClaim, PersonaClaimEvidence.claim_id == PersonaClaim.id)
            .join(PersonaVersion, PersonaClaim.version_id == PersonaVersion.id)
            .where(PersonaVersion.user_id == user_id)
        ).scalars()
    ]
    direct("model_calls", ModelCall)

    return {
        "exported_at": datetime.now().astimezone().isoformat(),
        "user": {
            "id": user.id,
            "email": user.email,
            "created_at": user.created_at.isoformat(),
        },
        "tables": tables,
    }
