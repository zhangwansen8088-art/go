"""Security headers, and signing out every other device."""

import uuid

import pytest

from app import auth

_REAL_SESSION_USER_ID = auth.session_user_id
_REAL_ENSURE_SELF = auth.ensure_self


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch):
    monkeypatch.setattr(auth, "session_user_id", _REAL_SESSION_USER_ID)
    monkeypatch.setattr(auth, "ensure_self", _REAL_ENSURE_SELF)
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", "test-secret-0123456789", raising=False)


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed_user(password: str = "correct horse") -> str:
    from app.db import SessionLocal
    from app.models.user import User

    email = f"hdr-{uuid.uuid4().hex}@example.com"
    with SessionLocal() as session:
        session.add(User(email=email, password_hash=auth.hash_password(password)))
        session.commit()
    return email


def test_every_response_carries_the_security_headers(client):
    response = client.get("/health")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    policy = response.headers["content-security-policy"]
    assert "default-src 'self'" in policy
    assert "frame-ancestors 'none'" in policy


def test_api_errors_carry_the_headers_too(client):
    response = client.get("/api/auth/me")

    assert response.status_code == 401
    assert response.headers["x-content-type-options"] == "nosniff"


def test_logout_all_ends_other_sessions_and_keeps_this_one(client):
    email = _seed_user()
    assert client.post(
        "/api/auth/login", json={"email": email, "password": "correct horse"}
    ).status_code == 200
    old_cookie = client.cookies.get(auth.SESSION_COOKIE)

    response = client.post("/api/auth/logout-all")
    assert response.status_code == 200
    new_cookie = client.cookies.get(auth.SESSION_COOKIE)
    assert new_cookie and new_cookie != old_cookie
    assert client.get("/api/auth/me").status_code == 200

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(), cookies={auth.SESSION_COOKIE: old_cookie}) as other:
        assert other.get("/api/auth/me").status_code == 401


def test_http_client_loggers_stay_below_info(client):
    # Request URLs can contain the Telegram bot token; INFO-level httpx logs
    # would write it to disk on every send.
    import logging

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
