"""Login endpoints: sign in, sign out, who am I, change my password.

The cookie is HttpOnly and SameSite=Lax; ``Secure`` is set only when the
request arrived over HTTPS so local development over plain HTTP still works.

There is no unauthenticated "set a password" route: changing a password needs
the current one, and an account created without a password gets its first one
from an operator on the server (``python -m app.set_password``). A fresh,
public deployment therefore cannot be claimed by whoever reaches it first.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, login_limits
from app.db import get_session
from app.models.user import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=auth.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        # nginx terminates TLS and the API sees plain http on the loopback;
        # X-Forwarded-Proto is how the request says it arrived over https.
        # Without it the cookie would ship without Secure in production.
        secure=(
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto") == "https"
        ),
        path="/",
    )


class LoginRequest(BaseModel):
    #: Caps stop a megabyte of "password" from reaching scrypt.
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    if not auth.is_configured():
        raise HTTPException(status_code=503, detail="login is not configured")

    client = login_limits.client_key(request)
    if login_limits.is_blocked(client):
        raise HTTPException(
            status_code=429,
            detail="too many failed attempts; try again later",
            headers={"Retry-After": str(login_limits.retry_after(client))},
        )

    user = session.execute(
        select(User).where(User.email == body.email.strip().lower())
    ).scalar_one_or_none()
    # One message for both cases: "no such email" and "wrong password" must not
    # be distinguishable to someone guessing.
    if user is None:
        # Same work as a wrong password: existence must not leak through timing.
        auth.verify_password(body.password, auth.timing_decoy_hash())
        login_limits.record_failure(client)
        raise HTTPException(status_code=401, detail="email or password is wrong")
    if not auth.verify_password(body.password, user.password_hash):
        login_limits.record_failure(client)
        raise HTTPException(status_code=401, detail="email or password is wrong")

    login_limits.clear(client)
    token = auth.issue_session(user.id, user.session_version)
    _set_session_cookie(response, request, token)
    return {"user_id": user.id, "email": user.email}


@router.post("/logout")
def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"signed_out": True}


@router.post("/logout-all")
def logout_all(
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """End every other session, keeping this one.

    Same mechanism as a password change: bump the generation and hand this
    device a cookie stamped with the new one.
    """
    user_id = auth.require_user(request)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="not signed in")
    user.session_version = (user.session_version or 0) + 1
    session.commit()
    _set_session_cookie(
        response, request, auth.issue_session(user.id, user.session_version)
    )
    return {"signed_out_others": True}


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(max_length=200)
    new_password: str = Field(max_length=200)


@router.post("/password")
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Change the signed-in account's own password.

    The old password is required even though the cookie already proves the
    session: a stolen cookie should not be enough to lock the owner out.

    The session generation is bumped, which ends every other session; this
    device is handed a fresh cookie so the person who made the change stays
    signed in.
    """
    user_id = auth.require_user(request)
    if len(body.new_password) < auth.MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=422,
            detail=f"password must be at least {auth.MIN_PASSWORD_LENGTH} characters",
        )
    user = session.get(User, user_id)
    if user is None or not auth.verify_password(body.old_password, user.password_hash):
        raise HTTPException(status_code=401, detail="current password is wrong")

    user.password_hash = auth.hash_password(body.new_password)
    user.session_version = (user.session_version or 0) + 1
    session.commit()
    _set_session_cookie(
        response, request, auth.issue_session(user.id, user.session_version)
    )
    return {"changed": True}


@router.get("/me")
def me(request: Request, session: Session = Depends(get_session)) -> dict[str, object]:
    user_id = auth.require_user(request)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="not signed in")
    return {"user_id": user.id, "email": user.email}
