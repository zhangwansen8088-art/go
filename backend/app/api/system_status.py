"""What this deployment has switched on, for the operator's eyes only.

Booleans and times, never secrets: the console shows "Telegram 已配置" rather
than a token, and "上次摘要 21:03" rather than a chat id. The route sits behind
the login cookie like every other ``/api/*`` route.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models.task import Task

router = APIRouter(prefix="/api", tags=["system"])


def _settings():
    from app.config import settings

    return settings


def _telegram_on(settings: Any) -> bool:
    return bool(
        settings.telegram_bot_token
        and settings.telegram_secret_token
        and settings.telegram_source_id
    )


def _whatsapp_on(settings: Any) -> bool:
    return bool(
        settings.whatsapp_app_secret
        and settings.whatsapp_verify_token
        and settings.whatsapp_access_token
        and settings.whatsapp_source_id
    )


def _facebook_on(settings: Any) -> bool:
    return bool(
        settings.facebook_app_secret
        and settings.facebook_verify_token
        and settings.facebook_page_access_token
        and settings.facebook_source_id
    )


@router.get("/system-status")
def system_status(
    user_id: int, session: Session = Depends(get_session)
) -> dict[str, Any]:
    settings = _settings()
    last_digest = session.execute(
        select(func.max(Task.created_at)).where(Task.task_type == "daily_digest")
    ).scalar_one_or_none()

    return {
        "server_time": datetime.now(timezone.utc).isoformat(),
        "gateways": {
            "telegram": {"configured": _telegram_on(settings)},
            "whatsapp": {"configured": _whatsapp_on(settings)},
            "facebook": {"configured": _facebook_on(settings)},
        },
        "digest": {
            "enabled": bool(settings.digest_enabled and settings.digest_chat_id),
            "hour": settings.digest_hour,
            "timezone": settings.digest_timezone,
            "user_id": settings.digest_user_id,
            "last_enqueued_at": last_digest,
        },
        "notify": {
            "enabled": bool(settings.notify_enabled and settings.notify_chat_id),
            "quiet": f"{settings.notify_quiet_start}-{settings.notify_quiet_end}",
            "user_id": settings.notify_user_id,
        },
    }