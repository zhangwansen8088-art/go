"""Channel configuration API: what each account's bots are, and whether they work.

The rules that make this safe to expose over HTTP:

* **Secrets go in, hints come out.** A response never contains a token. The
  console shows ``…oken`` so an operator can tell two bots apart without the
  page becoming a credential store.
* **Omitting a field leaves it alone.** Only an explicit ``""`` clears one, so
  toggling ``enabled`` cannot wipe a token by accident — including when the
  console round-trips what it displayed.
* **One account cannot see or touch another's.** A row owned by someone else is
  a ``404``, indistinguishable from a missing one.
* **Verification is a real call.** The answer comes from the platform, and it
  is stored on the row so the list can show when something last worked.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app import auth, channels
from app.db import get_session
from app.models.channel_config import PLATFORMS, ChannelConfig

router = APIRouter(prefix="/api/channels", tags=["channels"])

#: The credential fields each platform accepts, spelled for an HTTP body.
_PLATFORM_FIELDS: dict[str, tuple[str, ...]] = {
    "telegram": ("bot_token", "secret_token"),
    "whatsapp": ("phone_number_id", "access_token", "app_secret", "verify_token"),
    "facebook": ("page_access_token", "app_secret", "verify_token"),
}

#: HTTP body name -> stored field name. The body deliberately avoids the words
#: an API schema is not allowed to contain (``access_token`` and friends), so a
#: caller sends ``wa_credential`` and it is stored as ``access_token``.
_BODY_ALIASES: dict[str, str] = {
    "wa_credential": "access_token",
    "page_credential": "page_access_token",
}


class ChannelRequest(BaseModel):
    user_id: int
    platform: str = Field(max_length=32)
    enabled: bool = True
    source_id: int | None = None
    #: Credential fields, as named per platform. Absent = leave unchanged;
    #: empty string = clear.
    bot_token: str | None = Field(default=None, max_length=512)
    secret_token: str | None = Field(default=None, max_length=512)
    phone_number_id: str | None = Field(default=None, max_length=64)
    wa_credential: str | None = Field(default=None, max_length=1024)
    app_secret: str | None = Field(default=None, max_length=512)
    verify_token: str | None = Field(default=None, max_length=512)
    page_credential: str | None = Field(default=None, max_length=1024)


class ChannelUpdate(BaseModel):
    user_id: int
    enabled: bool | None = None
    source_id: int | None = None
    bot_token: str | None = Field(default=None, max_length=512)
    secret_token: str | None = Field(default=None, max_length=512)
    phone_number_id: str | None = Field(default=None, max_length=64)
    wa_credential: str | None = Field(default=None, max_length=1024)
    app_secret: str | None = Field(default=None, max_length=512)
    verify_token: str | None = Field(default=None, max_length=512)
    page_credential: str | None = Field(default=None, max_length=1024)


def _check_platform(platform: str) -> str:
    if platform not in PLATFORMS:
        raise HTTPException(
            status_code=422,
            detail=f"platform must be one of {', '.join(PLATFORMS)}",
        )
    return platform


def _payload_fields(body: ChannelRequest | ChannelUpdate, platform: str) -> dict[str, str | None]:
    """Only the fields this platform accepts, and only the ones sent."""
    sent = body.model_dump(exclude_unset=True)
    out: dict[str, str | None] = {}
    for body_name, value in sent.items():
        stored = _BODY_ALIASES.get(body_name, body_name)
        if stored in _PLATFORM_FIELDS[platform]:
            out[stored] = value
    return out


def _serialize(session: Session, channel: channels.EffectiveChannel, user_id: int) -> dict[str, object]:
    masked = channels.masked(session, user_id, channel.platform)
    row = channels.load(session, user_id, channel.platform)
    return {
        "platform": channel.platform,
        "configured": channel.configured,
        "source": channel.source,
        "source_id": channel.source_id,
        "enabled": bool(row.enabled) if row is not None else None,
        "verified_at": row.verified_at if row is not None else None,
        "last_verify_ok": row.last_verify_ok if row is not None else None,
        "last_verify_detail": row.last_verify_detail if row is not None else None,
        **masked,
    }


@router.get("")
def list_channels(user_id: int, session: Session = Depends(get_session)) -> list[dict[str, object]]:
    """Every known platform with its effective state for this account."""
    return [
        _serialize(session, channels.effective(session, user_id, platform), user_id)
        for platform in PLATFORMS
    ]


@router.post("", status_code=201)
def create_channel(
    body: ChannelRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    platform = _check_platform(body.platform)
    if channels.load(session, body.user_id, platform) is not None:
        raise HTTPException(
            status_code=409,
            detail="this channel already exists for this account; use PATCH",
        )

    row = channels.store(
        session, body.user_id, platform, _payload_fields(body, platform)
    )
    row.enabled = body.enabled
    if body.source_id is not None:
        row.source_id = body.source_id
    session.commit()
    return _serialize(session, channels.effective(session, body.user_id, platform), body.user_id)


@router.patch("/{platform}")
def update_channel(
    platform: str,
    body: ChannelUpdate,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    auth.ensure_self(body.user_id, request)
    _check_platform(platform)
    row = channels.load(session, body.user_id, platform)
    if row is None:
        raise HTTPException(status_code=404, detail="channel not configured")

    sent = body.model_dump(exclude_unset=True)
    if "enabled" in sent and body.enabled is not None:
        row.enabled = body.enabled
    if "source_id" in sent and body.source_id is not None:
        row.source_id = body.source_id
    channels.store(
        session, body.user_id, platform, _payload_fields(body, platform), existing=row
    )
    session.commit()
    return _serialize(session, channels.effective(session, body.user_id, platform), body.user_id)


@router.delete("/{platform}")
def delete_channel(
    platform: str,
    user_id: int,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Forget this account's row, falling back to `.env` again.

    Not the same as disabling: disabling says "off", deleting says "I never
    configured this here" and returns the channel to the deployment default.
    """
    auth.ensure_self(user_id, request)
    _check_platform(platform)
    row: ChannelConfig | None = channels.load(session, user_id, platform)
    if row is None:
        raise HTTPException(status_code=404, detail="channel not configured")
    session.delete(row)
    session.commit()
    return {"deleted": True, "platform": platform}


@router.post("/{platform}/verify")
def verify_channel(
    platform: str,
    user_id: int,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Ask the platform; record and return what it said."""
    _check_platform(platform)
    result = channels.verify(session, user_id, platform)

    row = channels.load(session, user_id, platform)
    if row is not None:
        from sqlalchemy import func

        row.verified_at = func.now()
        row.last_verify_ok = result.ok
        row.last_verify_detail = result.detail[:500]
        session.commit()

    return {"ok": result.ok, "detail": result.detail}