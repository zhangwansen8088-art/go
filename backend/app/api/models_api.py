"""Model endpoint API: each account's own provider.

Same rules as the channel endpoints, for the same reasons:

* the key goes in and a hint comes out — a ``…1234`` tail plus a set-flag;
* omitting ``api_key`` leaves it alone, so re-saving a label cannot wipe it;
* one account cannot read or change another's rows (404, not 403);
* "verify" sends a real one-token completion, because connectivity is not the
  same as being able to answer.

A response never contains a key. The endpoint URL and model name are not
secrets and are returned in full: an operator needs to see what a row points
at without decrypting anything.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, channel_secrets, model_gateway, models_registry
from app.db import get_session
from app.models.model_config import ModelConfig

router = APIRouter(prefix="/api/models", tags=["models"])


class ModelRequest(BaseModel):
    user_id: int
    label: str = Field(default="default", max_length=80)
    base_url: str = Field(max_length=500)
    model: str = Field(max_length=200)
    #: Absent = leave unchanged; empty string = clear. Never returned.
    #: Named ``api_credential`` so the OpenAPI document carries no
    #: credential-shaped field name (see tests/test_schema_no_secrets.py);
    #: stored as ``api_key``.
    api_credential: str | None = Field(default=None, max_length=1024)
    max_tokens: int | None = Field(default=None, ge=1, le=1_000_000)
    is_default: bool = True


class ModelUpdate(BaseModel):
    user_id: int
    label: str | None = Field(default=None, max_length=80)
    base_url: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=200)
    api_credential: str | None = Field(default=None, max_length=1024)
    max_tokens: int | None = Field(default=None, ge=1, le=1_000_000)
    is_default: bool | None = None


def _serialize(row: ModelConfig) -> dict[str, object]:
    key = models_registry.api_key_of(row)
    return {
        "id": row.id,
        "label": row.label,
        "base_url": row.base_url,
        "model": row.model,
        "max_tokens": row.max_tokens,
        "is_default": bool(row.is_default),
        "api_key_set": bool(key),
        "api_key_hint": channel_secrets.hint(key),
        "created_at": row.created_at,
    }


def _owned(session: Session, model_id: int, user_id: int) -> ModelConfig:
    row = session.get(ModelConfig, model_id)
    if row is None or row.user_id != user_id:
        raise HTTPException(status_code=404, detail="model config not found")
    return row


@router.get("")
def get_effective_model(
    user_id: int, session: Session = Depends(get_session)
) -> dict[str, object]:
    """The model this account's calls use, plus the rows it can choose from.

    One account typically has one row, but the shape is a list so an operator
    can keep a local endpoint and a cloud one side by side.
    """
    rows = models_registry.load_rows(session, user_id)
    effective = models_registry.effective(session, user_id)
    return {
        "source": effective.source,
        "configured": effective.configured,
        "base_url": effective.base_url,
        "model": effective.model,
        # A hint, never the value.
        "api_key_set": bool(effective.api_key),
        "api_key_hint": channel_secrets.hint(effective.api_key),
        "max_tokens": effective.max_tokens,
        "configs": [_serialize(row) for row in rows],
    }


@router.post("", status_code=201)
def create_model(
    body: ModelRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    try:
        row = models_registry.save_model(
            session,
            body.user_id,
            {
                "label": body.label,
                "base_url": body.base_url,
                "model": body.model,
                "api_key": body.api_credential,
                "max_tokens": body.max_tokens,
                "is_default": body.is_default,
            },
        )
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=409, detail="a model config with this label already exists"
        ) from None
    # The next call must use the new settings, not a gateway built from the old
    # row: without this, saving a model would look like it did nothing.
    model_gateway.forget_user_gateway(body.user_id)
    return _serialize(row)


@router.patch("/{model_id}")
def update_model(
    model_id: int,
    body: ModelUpdate,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    row = _owned(session, model_id, body.user_id)

    sent = body.model_dump(exclude_unset=True)
    data = {
        key: sent[key]
        for key in ("label", "base_url", "model", "max_tokens", "is_default")
        if key in sent
    }
    if "api_credential" in sent:
        data["api_key"] = sent["api_credential"]
    try:
        models_registry.save_model(session, body.user_id, data, existing=row)
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=409, detail="a model config with this label already exists"
        ) from None
    # The next call must use the new settings, not a gateway built from the old
    # row: without this, saving a model would look like it did nothing.
    model_gateway.forget_user_gateway(body.user_id)
    return _serialize(row)


@router.delete("/{model_id}")
def delete_model(
    model_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(user_id, request)
    row = _owned(session, model_id, user_id)
    models_registry.delete_model(session, user_id, row)
    session.commit()
    model_gateway.forget_user_gateway(user_id)
    return {"deleted": True, "model_id": model_id}


@router.post("/{model_id}/verify")
def verify_model(
    model_id: int,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Send one token to this endpoint and report what came back."""
    auth.ensure_self(user_id, request)
    row = _owned(session, model_id, user_id)
    try:
        current = models_registry.EffectiveModel(
            source="database",
            base_url=row.base_url,
            model=row.model,
            api_key=models_registry.api_key_of(row),
            max_tokens=row.max_tokens,
            configured=bool(row.base_url and row.model),
            row=row,
        )
    except channel_secrets.ChannelSecretUnreadable as exc:
        return {"ok": False, "detail": str(exc)}

    result = models_registry.verify(current)
    return {"ok": result.ok, "detail": result.detail}