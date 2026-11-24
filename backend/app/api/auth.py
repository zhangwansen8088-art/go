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
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth
from app.db import get_session
from app.models.user import User

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    if not auth.is_configured():
        raise HTTPException(status_code=503, detail="login is not configured")
    user = session.execute(
        select(User).where(User.email == body.email.strip())
    ).scalar_one_or_none()
    # One message for both cases: "no such email" and "wrong password" must not
    # be distinguishable to someone guessing.
    if user is None or not auth.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="email or password is wrong")

    token = auth.issue_session(user.id)
    response.set_cookie(
        auth.SESSION_COOKIE,
        token,
        max_age=auth.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )
    return {"user_id": user.id, "email": user.email}


@router.post("/logout")
def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"signed_out": True}


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


@router.post("/password")
def change_password(
    body: ChangePasswordRequest,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    """Change the signed-in account's own password.

    The old password is required even though the cookie already proves the
    session: a stolen cookie should not be enough to lock the owner out.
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
    session.commit()
    return {"changed": True}


@router.get("/me")
def me(request: Request, session: Session = Depends(get_session)) -> dict[str, object]:
    user_id = auth.require_user(request)
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="not signed in")
    return {"user_id": user.id, "email": user.email}
