"""Which model an account's calls use, and how a row becomes one.

Resolution mirrors the channel layer, for the same reason: an account that has
configured nothing must behave exactly as before this table existed.

1. the account has a row marked default → that row;
2. it has rows but none marked → the oldest, so a half-finished setup still
   works instead of silently running on the wrong account's key;
3. no rows → ``.env``.

A row that cannot be decrypted **raises**. Falling back to ``.env`` there would
mean an account that tried to use its own key quietly bills the deployment's,
which is worse than an error nobody can miss.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app import channel_secrets
from app.models.model_config import ModelConfig

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class EffectiveModel:
    """What a call should use for one account."""

    #: database | env
    source: str
    base_url: str | None
    model: str | None
    api_key: str
    max_tokens: int | None
    configured: bool
    #: The row this came from, when it came from the database.
    row: ModelConfig | None = None

    def as_gateway_kwargs(self) -> dict[str, object]:
        return {
            "base_url": self.base_url or "",
            "model": self.model or "",
            "api_key": self.api_key,
            "max_tokens": self.max_tokens,
        }


def _settings():
    from app.config import settings

    return settings


def load_rows(session: Session, user_id: int) -> list[ModelConfig]:
    return list(
        session.execute(
            select(ModelConfig)
            .where(ModelConfig.user_id == user_id)
            .order_by(ModelConfig.id)
        ).scalars()
    )


def _selected(rows: list[ModelConfig]) -> ModelConfig | None:
    if not rows:
        return None
    for row in rows:
        if row.is_default:
            return row
    return rows[0]


def api_key_of(row: ModelConfig) -> str:
    """The row's key, or ``""`` when it has none.

    An empty key is legitimate: a local Ollama endpoint needs none, and
    treating "no key" as a configuration error would make the one case that
    needs no secret the one case that cannot be saved.
    """
    if not row.secret_blob:
        return ""
    return channel_secrets.decrypt(row.secret_blob)


def effective(session: Session | None, user_id: int | None, settings=None) -> EffectiveModel:
    """The model settings a call for ``user_id`` should use."""
    settings = settings or _settings()

    if session is not None and user_id is not None:
        row = _selected(load_rows(session, user_id))
        if row is not None:
            return EffectiveModel(
                source="database",
                base_url=row.base_url,
                model=row.model,
                api_key=api_key_of(row),
                max_tokens=row.max_tokens,
                configured=bool(row.base_url and row.model),
                row=row,
            )

    base_url = getattr(settings, "model_base_url", None)
    model = getattr(settings, "model_name", None)
    return EffectiveModel(
        source="env",
        base_url=base_url,
        model=model,
        api_key=getattr(settings, "model_api_key", None) or "",
        max_tokens=None,
        configured=bool(base_url and model),
    )


# --------------------------------------------------------------------------
# writes
# --------------------------------------------------------------------------


def save_model(
    session: Session,
    user_id: int,
    data: dict[str, object],
    *,
    existing: ModelConfig | None = None,
) -> ModelConfig:
    """Create or update one row. ``data['api_key'] is None`` keeps the old key."""
    row = existing
    if row is None:
        row = ModelConfig(
            user_id=user_id,
            label=str(data.get("label") or "default"),
            base_url=str(data.get("base_url") or ""),
            model=str(data.get("model") or ""),
        )
        session.add(row)
        session.flush()

    for field in ("label", "base_url", "model"):
        value = data.get(field)
        if value is not None:
            setattr(row, field, str(value))
    if data.get("max_tokens") is not None:
        row.max_tokens = int(data["max_tokens"])  # type: ignore[arg-type]

    key = data.get("api_key")
    if key is not None:
        text = str(key)
        row.secret_blob = channel_secrets.encrypt(text) if text else None

    if data.get("is_default") is True:
        make_default(session, user_id, row)

    return row


def make_default(session: Session, user_id: int, row: ModelConfig) -> None:
    """Mark ``row`` as the default, clearing the marker from the others first.

    The partial unique index would otherwise reject the second row; clearing
    first means the operation is a swap rather than a constraint conflict.
    """
    session.execute(
        update(ModelConfig)
        .where(ModelConfig.user_id == user_id, ModelConfig.id != row.id)
        .values(is_default=False)
    )
    row.is_default = True
    session.flush()


def delete_model(session: Session, user_id: int, row: ModelConfig) -> None:
    session.delete(row)
    session.flush()


# --------------------------------------------------------------------------
# verification
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    detail: str


def _post(url: str, **kwargs) -> httpx.Response:
    """Indirection so tests never open a socket."""
    return httpx.post(url, timeout=_TIMEOUT_SECONDS, **kwargs)


def verify(model: EffectiveModel) -> VerifyResult:
    """Send the smallest possible completion and report what came back.

    A plain connectivity check (``GET /models``) passes against endpoints that
    cannot actually complete — and completing is what the pipeline needs. One
    token is cheap enough to be honest.
    """
    if not model.configured:
        return VerifyResult(False, "model is not configured for this account")

    payload = {
        "model": model.model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
    }
    headers = {"Content-Type": "application/json"}
    if model.api_key:
        headers["Authorization"] = f"Bearer {model.api_key}"

    try:
        response = _post(
            f"{(model.base_url or '').rstrip('/')}/chat/completions",
            json=payload,
            headers=headers,
        )
    except httpx.HTTPError as exc:
        logger.warning("model verify failed: %s", exc)
        return VerifyResult(False, f"endpoint unreachable: {type(exc).__name__}")

    if response.status_code >= 400:
        # The provider's own message, which is what tells an operator whether
        # the key is wrong, the model name is wrong, or the quota is out.
        detail = ""
        try:
            body = response.json()
            detail = str(
                ((body.get("error") or {}).get("message")) or ""
            ) if isinstance(body, dict) else ""
        except ValueError:
            pass
        return VerifyResult(
            False,
            f"provider returned {response.status_code}"
            + (f": {detail[:200]}" if detail else ""),
        )

    try:
        body = response.json()
    except ValueError:
        return VerifyResult(False, f"provider returned {response.status_code} with no JSON")

    echoed = str((body.get("model") or model.model)) if isinstance(body, dict) else model.model
    return VerifyResult(True, f"connected; {echoed} answered")