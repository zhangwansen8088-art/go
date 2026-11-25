"""Login: password hashing and signed session cookies.

Standard library only — ``hashlib.scrypt`` for passwords, HMAC-SHA256 for the
cookie. Adding a JWT library for one signed value with one field would be
dependency for its own sake.

The threat this closes: V1 let every request *state* its ``user_id``, so
anyone who could reach the API could read and write any account. With these
cookies the server decides, and :func:`ensure_self` rejects a request that
names somebody else.

``AUTH_SECRET`` is what makes a cookie unforgeable. If it is unset, login
refuses to issue sessions rather than signing with an empty key.
"""

from __future__ import annotations

import hashlib
import hmac
from functools import lru_cache
import secrets
import time

from fastapi import HTTPException, Request

SESSION_COOKIE = "sa_session"
#: 30 days: this is a personal console, not a bank; re-login friction buys
#: nothing here.
SESSION_TTL_SECONDS = 30 * 24 * 3600

#: Shared by account creation, self-service change and the console tool so the
#: three cannot drift apart.
MIN_PASSWORD_LENGTH = 8

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1


def _secret() -> bytes:
    from app.config import settings

    return (settings.auth_secret or "").encode("utf-8")


def is_configured() -> bool:
    return bool(_secret())


def hash_password(password: str) -> str:
    """``scrypt$n$r$p$salt$hash`` — parameters travel with the hash."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


@lru_cache(maxsize=1)
def timing_decoy_hash() -> str:
    """A real hash to verify against when the account does not exist.

    Without this, "no such email" returns before the scrypt work "wrong
    password" pays for, and the difference tells an attacker which addresses
    are registered.
    """
    return hash_password("decoy-password-never-matches")


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check; a NULL or malformed hash never authenticates."""
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(digest_hex) // 2,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def issue_session(user_id: int, session_version: int = 0) -> str:
    """``v2.<uid>.<generation>.<expires>.<sig>`` — the signature covers the first four."""
    if not is_configured():
        raise RuntimeError("AUTH_SECRET is not set; cannot issue sessions")
    expires = int(time.time()) + SESSION_TTL_SECONDS
    payload = f"v2.{user_id}.{session_version}.{expires}"
    signature = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def read_session(token: str | None) -> tuple[int, int] | None:
    """``(user_id, session_version)`` behind a valid cookie, else ``None``.

    Cookies minted before generations existed (``v1``) are read as generation
    0, which is the value every user starts with — so this change signs nobody
    out, and the first password change ends those cookies like any other.
    """
    if not token or not is_configured():
        return None
    parts = token.split(".")
    if len(parts) == 5 and parts[0] == "v2":
        payload = ".".join(parts[:4])
        signature = parts[4]
    elif len(parts) == 4 and parts[0] == "v1":
        payload = ".".join(parts[:3])
        signature = parts[3]
    else:
        return None
    expected = hmac.new(_secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        if len(parts) == 5:
            user_id, version, expires = int(parts[1]), int(parts[2]), int(parts[3])
        else:
            user_id, version, expires = int(parts[1]), 0, int(parts[2])
    except ValueError:
        return None
    if expires < time.time():
        return None
    return user_id, version


def session_user_id(request: Request) -> int | None:
    """The signed-in user, or ``None`` if the cookie is stale.

    The cookie proves what it claims; the database decides whether that claim
    is still current. A password change bumps ``session_version``, so every
    cookie issued before it stops matching here.
    """
    claims = read_session(request.cookies.get(SESSION_COOKIE))
    if claims is None:
        return None
    user_id, version = claims
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        current = session.execute(
            select(User.session_version).where(User.id == user_id)
        ).scalar_one_or_none()
    if current is None or current != version:
        return None
    return user_id


def require_user(request: Request) -> int:
    user_id = session_user_id(request)
    if user_id is None:
        raise HTTPException(status_code=401, detail="not signed in")
    return user_id


def ensure_self(user_id: int, request: Request) -> None:
    """Reject a request that names an account other than the signed-in one."""
    if session_user_id(request) != user_id:
        raise HTTPException(status_code=403, detail="not your account")
