"""Encryption for channel credentials held in the database.

The key lives in the environment (``CREDENTIAL_KEY``), never in the database.
That is the whole point: a leaked database dump must not be enough to read
somebody's bot token, and a leaked backup of the key alone must not be enough
either.

Fernet is used rather than something hand-rolled. A secret-at-rest scheme has
exactly one failure mode that matters — silent degradation — and a nonce reuse
or a missing authentication tag is the kind of mistake that looks correct until
it is not. Fernet is AEAD, versioned, and its key format is a single url-safe
base64 string an operator can paste into ``.env``.

**Key rotation.** Fernet supports ``MultiFernet``: put the new key first and
the old one after it, and ``decrypt`` tries each while ``encrypt`` always uses
the new one. The console's re-save then re-encrypts under the new key on the
next edit. Nothing here needs to know about that — it is a property of the
value an operator puts in ``CREDENTIAL_KEY``.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class ChannelKeyMissing(RuntimeError):
    """``CREDENTIAL_KEY`` is not configured.

    Raised at the point of use rather than at startup: a deployment that never
    stores a channel must keep working without a key, and one that does store
    them must fail loudly the moment it tries to read one.
    """


class ChannelSecretUnreadable(RuntimeError):
    """The stored blob cannot be decrypted with the configured key."""


def _key() -> str | None:
    from app.config import settings

    value = (settings.credential_key or "").strip()
    return value or None


def _fernet() -> MultiFernet:
    value = _key()
    if value is None:
        raise ChannelKeyMissing("CREDENTIAL_KEY is not set")
    # Comma-separated so rotation is "new,old" in one value.
    keys = [part.strip() for part in value.split(",") if part.strip()]
    try:
        return MultiFernet([Fernet(key.encode()) for key in keys])
    except (ValueError, TypeError) as exc:
        raise ChannelKeyMissing(
            "CREDENTIAL_KEY is not a valid Fernet key (32 url-safe base64 bytes)"
        ) from exc


def encrypt(plaintext: str) -> str:
    """Ciphertext for storage. Never returns the input."""
    return _fernet().encrypt(plaintext.encode()).decode()


def decrypt(blob: str) -> str:
    """The original text, or :class:`ChannelSecretUnreadable`.

    Deliberately not ``None`` on failure: a channel whose token cannot be read
    must stop working, not silently fall through to `.env` and reach the wrong
    bot.
    """
    try:
        return _fernet().decrypt(blob.encode()).decode()
    except InvalidToken as exc:
        raise ChannelSecretUnreadable(
            "stored credential could not be decrypted; was CREDENTIAL_KEY changed?"
        ) from exc


def hint(plaintext: str | None) -> str | None:
    """A masked tail for display: enough to recognise, not enough to use."""
    if not plaintext:
        return None
    tail = plaintext[-4:]
    return f"…{tail}"