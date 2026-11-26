"""Which credentials a channel actually uses, and whether the platform agrees.

The resolution order is the whole compatibility story:

1. a row exists and is **enabled** → the database wins, always;
2. a row exists but is **disabled** → the channel is deliberately off, and
   ``.env`` is *not* consulted (otherwise "off" would mean nothing on a
   deployment that still has tokens in the environment);
3. no row → ``.env``, exactly as before this table existed.

Every caller that needs to talk to a platform goes through :func:`effective`,
so the fallback rule has one implementation instead of one per call site.

The platform fields each platform needs are declared in :data:`FIELDS` rather
than hard-coded per branch, which is what keeps the API, the console and the
verification code agreeing on what "configured" means.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import channel_secrets
from app.models.channel_config import PLATFORMS, ChannelConfig

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 20.0

#: The fields each platform stores, and which of them are secret.
#:
#: ``required`` fields decide whether a channel counts as configured at all.
#: ``source`` never appears here: it is the inbound landing point, not a
#: credential, and lives in its own column.
FIELDS: dict[str, dict[str, tuple[bool, bool]]] = {
    # field name -> (required, secret)
    "telegram": {
        "bot_token": (True, True),
        "secret_token": (True, True),
    },
    # ``phone_number_id`` and ``access_token`` are required to *send*, not to
    # receive: the webhook only needs the app secret and the verify token, and
    # that is what decided "configured" before this table existed. Keeping the
    # two notions apart means a receive-only channel that already works does
    # not start reporting itself as broken.
    "whatsapp": {
        "phone_number_id": (False, False),
        "access_token": (False, True),
        "app_secret": (True, True),
        "verify_token": (True, True),
    },
    "facebook": {
        "page_access_token": (True, True),
        "app_secret": (True, True),
        "verify_token": (True, True),
    },
}

#: ``.env`` setting for each field, used by the fallback path.
ENV_FIELD: dict[str, dict[str, str]] = {
    "telegram": {
        "bot_token": "telegram_bot_token",
        "secret_token": "telegram_secret_token",
    },
    "whatsapp": {
        "phone_number_id": "whatsapp_phone_number_id",
        "access_token": "whatsapp_access_token",
        "app_secret": "whatsapp_app_secret",
        "verify_token": "whatsapp_verify_token",
    },
    "facebook": {
        "page_access_token": "facebook_page_access_token",
        "app_secret": "facebook_app_secret",
        "verify_token": "facebook_verify_token",
    },
}

#: ``.env`` setting naming the user/source pair a platform's messages land on.
ENV_USER: dict[str, str] = {
    "telegram": "telegram_user_id",
    "whatsapp": "whatsapp_user_id",
    "facebook": "facebook_user_id",
}
ENV_SOURCE: dict[str, str] = {
    "telegram": "telegram_source_id",
    "whatsapp": "whatsapp_source_id",
    "facebook": "facebook_source_id",
}


@dataclass(frozen=True)
class EffectiveChannel:
    """What a caller should actually use for one account and platform."""

    platform: str
    #: database | env | none (no row, no env credentials, or disabled)
    source: str
    fields: dict[str, str]
    source_id: int | None
    #: False when a required field is missing, or the row is disabled.
    configured: bool
    #: The account this resolves to, when known (webhook resolution fills it).
    user_id: int | None = None


def _settings():
    from app.config import settings

    return settings


def _env_values(platform: str, settings=None) -> dict[str, str]:
    settings = settings or _settings()
    values: dict[str, str] = {}
    for field, setting_name in ENV_FIELD[platform].items():
        raw = getattr(settings, setting_name, None)
        if raw:
            values[field] = str(raw)
    return values


def _env_source_id(platform: str, settings=None) -> int | None:
    raw = getattr(settings or _settings(), ENV_SOURCE[platform], None)
    return int(raw) if isinstance(raw, int) else None


def load(session: Session, user_id: int, platform: str) -> ChannelConfig | None:
    return session.execute(
        select(ChannelConfig).where(
            ChannelConfig.user_id == user_id, ChannelConfig.platform == platform
        )
    ).scalar_one_or_none()


def _decode(row: ChannelConfig) -> dict[str, str]:
    if not row.secret_blob:
        return {}
    import json

    try:
        data = json.loads(channel_secrets.decrypt(row.secret_blob))
    except channel_secrets.ChannelSecretUnreadable:
        # Loud on purpose: a channel that cannot be decrypted must not quietly
        # fall back to `.env` and start answering as the wrong bot.
        logger.exception("channel %s/%s could not be decrypted", row.user_id, row.platform)
        raise
    return {k: str(v) for k, v in data.items() if v}


def effective(session: Session, user_id: int | None, platform: str, settings=None) -> EffectiveChannel:
    """The credentials a request for ``user_id`` on ``platform`` should use."""
    if platform not in PLATFORMS:
        return EffectiveChannel(platform, "none", {}, None, False)

    row = load(session, user_id, platform) if user_id is not None else None
    if row is not None:
        if not row.enabled:
            # Deliberately off. `.env` must not resurrect it: on a deployment
            # that still has tokens set, "off" would otherwise mean nothing.
            return EffectiveChannel(platform, "none", {}, row.source_id, False)
        fields = _decode(row)
        required = [name for name, (req, _) in FIELDS[platform].items() if req]
        configured = all(fields.get(name) for name in required)
        return EffectiveChannel(
            platform, "database", fields, row.source_id, configured
        )

    env_fields = _env_values(platform, settings)
    required = [name for name, (req, _) in FIELDS[platform].items() if req]
    configured = all(env_fields.get(name) for name in required)
    return EffectiveChannel(
        platform,
        "env" if env_fields else "none",
        env_fields,
        _env_source_id(platform, settings),
        configured,
    )


def effective_for_webhook(session: Session, platform: str, settings=None) -> EffectiveChannel:
    """The effective channel for whichever account owns this platform's webhook.

    Used on the webhook path, where the URL names only the platform. When the
    owner cannot be resolved the channel reports ``configured=False`` and
    ``user_id=None``; callers turn that into the same 404 they returned when a
    platform was not set up in `.env`.
    """
    owner = resolve_webhook_owner(session, platform, settings)
    if owner.user_id is None:
        # No account owns this webhook. The credentials may still be valid in
        # `.env` (a deployment that never set ``*_USER_ID`` relied on that
        # before this table existed), so fall back to them: refusing here would
        # break a working gateway over an unrelated setting.
        base = effective(session, None, platform, settings)
        return EffectiveChannel(
            platform, base.source, base.fields, base.source_id, base.configured,
            user_id=None,
        )
    base = effective(session, owner.user_id, platform, settings)
    return EffectiveChannel(
        platform, base.source, base.fields, base.source_id, base.configured,
        user_id=owner.user_id,
    )


def store(
    session: Session,
    user_id: int,
    platform: str,
    fields: dict[str, str | None],
    *,
    existing: ChannelConfig | None = None,
) -> ChannelConfig:
    """Merge ``fields`` into the row, encrypting the whole map.

    ``None`` means "leave this field alone" — that is what makes an update that
    only toggles ``enabled`` keep the stored token. An empty string clears it.
    """
    row = existing or load(session, user_id, platform)
    if row is None:
        row = ChannelConfig(user_id=user_id, platform=platform)
        session.add(row)
        session.flush()

    current = _decode(row) if row.secret_blob else {}
    for name, value in fields.items():
        if name not in FIELDS[platform]:
            continue
        if value is None:
            continue
        if value == "":
            current.pop(name, None)
        else:
            current[name] = value

    import json

    row.secret_blob = channel_secrets.encrypt(json.dumps(current, ensure_ascii=False))
    return row


def masked(session: Session, user_id: int, platform: str) -> dict[str, object]:
    """The fields a console may see: hints and set-flags, never values."""
    channel = effective(session, user_id, platform)
    out: dict[str, object] = {}
    for field, (_required, is_secret) in FIELDS[platform].items():
        value = channel.fields.get(field)
        if is_secret:
            out[f"{field}_set"] = bool(value)
            out[f"{field}_hint"] = channel_secrets.hint(value)
        else:
            out[field] = value
    return out


# --------------------------------------------------------------------------
# which account a webhook belongs to
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class WebhookOwner:
    """The account a platform's inbound webhook should be delivered to."""

    user_id: int | None
    #: database | env, or "none" when nothing resolved.
    source: str
    #: Set when the platform cannot be routed unambiguously.
    error: str | None = None


def resolve_webhook_owner(session: Session, platform: str, settings=None) -> WebhookOwner:
    """Find the account a platform's webhook belongs to.

    Neither Telegram nor Meta puts an account in the URL, so the account has to
    be inferred from configuration. The inference is deliberately strict:

    * exactly one account has the platform **enabled** → that account;
    * none does → ``.env``'s ``*_USER_ID``, the pre-existing behaviour;
    * more than one → an error. Picking a winner would deliver one person's
      messages into another person's account, which is the worst thing this
      feature could do. The operator resolves it by disabling one.
    """
    if platform not in PLATFORMS:
        return WebhookOwner(None, "none", f"unknown platform {platform!r}")

    owners = session.execute(
        select(ChannelConfig.user_id).where(
            ChannelConfig.platform == platform, ChannelConfig.enabled.is_(True)
        )
    ).scalars().all()

    if len(owners) == 1:
        return WebhookOwner(owners[0], "database")
    if len(owners) > 1:
        return WebhookOwner(
            None,
            "none",
            (
                f"more than one account has {platform} enabled "
                f"({len(owners)}); disable all but one in the console"
            ),
        )

    env_user = getattr(settings or _settings(), ENV_USER[platform], None)
    if isinstance(env_user, int):
        return WebhookOwner(env_user, "env")
    return WebhookOwner(None, "none", f"no account is configured for {platform}")


# --------------------------------------------------------------------------
# verification
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    detail: str


def _get(url: str, **kwargs) -> httpx.Response:
    """Indirection so tests never open a socket."""
    return httpx.get(url, timeout=_TIMEOUT_SECONDS, **kwargs)


def verify(session: Session, user_id: int | None, platform: str) -> VerifyResult:
    """Ask the platform who these credentials are.

    The answer names the identity it confirmed ("@my_assistant", a display
    phone number, a page name) — "OK" alone would not tell an operator whether
    they connected the bot they meant to.
    """
    channel = effective(session, user_id, platform)
    if not channel.configured:
        return VerifyResult(False, "channel is not configured for this account")

    try:
        if platform == "telegram":
            return _verify_telegram(channel.fields)
        if platform == "whatsapp":
            return _verify_whatsapp(channel.fields)
        if platform == "facebook":
            return _verify_facebook(channel.fields)
    except httpx.HTTPError as exc:
        logger.warning("channel verify %s failed: %s", platform, exc)
        return VerifyResult(False, f"platform unreachable: {type(exc).__name__}")
    return VerifyResult(False, "unknown platform")


def _verify_telegram(fields: dict[str, str]) -> VerifyResult:
    token = fields.get("bot_token") or ""
    response = _get(f"https://api.telegram.org/bot{token}/getMe")
    try:
        data = response.json()
    except ValueError:
        return VerifyResult(False, f"platform returned {response.status_code} with no JSON")
    if not data.get("ok"):
        # Telegram's own description, which is "Unauthorized" for a bad token.
        return VerifyResult(False, str(data.get("description") or "rejected"))
    result = data.get("result") or {}
    username = result.get("username")
    return VerifyResult(
        True, f"connected as @{username}" if username else "connected"
    )


def _verify_whatsapp(fields: dict[str, str]) -> VerifyResult:
    phone_id = fields.get("phone_number_id") or ""
    token = fields.get("access_token") or ""
    response = _get(
        f"https://graph.facebook.com/v21.0/{phone_id}",
        params={"fields": "display_phone_number,verified_name"},
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        data = response.json()
    except ValueError:
        return VerifyResult(False, f"platform returned {response.status_code} with no JSON")
    if "error" in data:
        error = data.get("error") or {}
        return VerifyResult(False, str(error.get("message") or "rejected"))
    number = data.get("display_phone_number")
    name = data.get("verified_name")
    if number and name:
        return VerifyResult(True, f"{name} ({number})")
    return VerifyResult(True, str(number or name or "connected"))


def _verify_facebook(fields: dict[str, str]) -> VerifyResult:
    token = fields.get("page_access_token") or ""
    response = _get(
        "https://graph.facebook.com/v21.0/me",
        params={"fields": "name,id"},
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        data = response.json()
    except ValueError:
        return VerifyResult(False, f"platform returned {response.status_code} with no JSON")
    if "error" in data:
        error = data.get("error") or {}
        return VerifyResult(False, str(error.get("message") or "rejected"))
    name = data.get("name")
    return VerifyResult(True, f"connected as {name}" if name else "connected")