"""What this deployment has switched on, for the operator's eyes only.

Booleans and times, never secrets: the console shows "Telegram 已配置" rather
than a token, and "上次摘要 21:03" rather than a chat id. The route sits behind
the login cookie like every other ``/api/*`` route.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    failed_24h = session.execute(
        select(func.count())
        .select_from(Task)
        .where(Task.status == "failed", Task.finished_at >= since)
    ).scalar_one()
    last_failure = session.execute(
        select(Task.error, Task.finished_at)
        .where(Task.status == "failed", Task.finished_at.is_not(None))
        .order_by(Task.finished_at.desc())
        .limit(1)
    ).first()

    return {
        "server_time": datetime.now(timezone.utc).isoformat(),
        "gateways": {
            "telegram": {"configured": _telegram_on(settings)},
            "whatsapp": {"configured": _whatsapp_on(settings)},
            "facebook": {"configured": _facebook_on(settings)},
        },
        "media": {
            # Sidecars are reached over the compose network; the URL is the
            # only switch (app/ocr.py and app/asr.py treat empty as disabled).
            "ocr": bool(settings.ocr_base_url),
            "asr": bool(settings.asr_base_url),
        },
        "digest": {
            "enabled": bool(settings.digest_enabled and settings.digest_chat_id),
            "hour": settings.digest_hour,
            "timezone": settings.digest_timezone,
            "user_id": settings.digest_user_id,
            "last_enqueued_at": last_digest,
        },
        "tasks": {
            "failed_24h": int(failed_24h),
            "last_failed_at": last_failure[1] if last_failure else None,
            # One truncated line is enough to point at a cause; the full text
            # is in the worker log.
            "last_error": (last_failure[0] or "")[:200] if last_failure else None,
        },
        "notify": {
            "enabled": bool(settings.notify_enabled and settings.notify_chat_id),
            "quiet": f"{settings.notify_quiet_start}-{settings.notify_quiet_end}",
            "user_id": settings.notify_user_id,
        },
    }