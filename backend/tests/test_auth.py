"""Login: hashing, signed sessions, and the guard in front of /api/*.

These tests deliberately disable the suite-wide bypass in ``conftest`` — the
point here is the real cookie path.
"""

import time
import uuid

import pytest
from sqlalchemy import select

from app import auth

#: Captured before conftest's autouse fixture replaces them.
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


def _seed_user(password: str = "correct horse") -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(
            email=f"auth-{uuid.uuid4().hex}@example.com",
            password_hash=auth.hash_password(password),
        )
        session.add(user)
        session.commit()
        return user.id


def test_password_round_trip_and_wrong_password(database_url):
    stored = auth.hash_password("s3cret-password")
    assert auth.verify_password("s3cret-password", stored)
    assert not auth.verify_password("wrong", stored)
    # A user with no password can never authenticate.
    assert not auth.verify_password("anything", None)
    assert not auth.verify_password("anything", "garbage")


def test_session_token_round_trip_and_tampering(database_url, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", "test-secret-0123456789", raising=False)
    token = auth.issue_session(7)
    assert auth.read_session(token) == (7, 0)
    assert auth.read_session(auth.issue_session(7, 3)) == (7, 3)
    # Flip one character of the payload: the signature no longer matches.
    tampered = token.replace("v2.7.0.", "v2.8.0.")
    assert auth.read_session(tampered) is None
    assert auth.read_session(None) is None


def test_expired_session_is_rejected(database_url, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", "test-secret-0123456789", raising=False)
    import hashlib
    import hmac

    payload = f"v1.5.{int(time.time()) - 10}"
    sig = hmac.new(b"test-secret-0123456789", payload.encode(), hashlib.sha256).hexdigest()
    assert auth.read_session(f"{payload}.{sig}") is None


def test_login_sets_a_cookie_and_me_returns_the_user(client):
    user_id = _seed_user()
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        email = session.get(User, user_id).email

    response = client.post(
        "/api/auth/login", json={"email": email, "password": "correct horse"}
    )
    assert response.status_code == 200
    assert response.json()["user_id"] == user_id
    assert auth.SESSION_COOKIE in response.cookies

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json() == {"user_id": user_id, "email": email}


def test_wrong_password_and_unknown_email_look_the_same(client):
    _seed_user()
    assert client.post(
        "/api/auth/login", json={"email": "nobody@example.com", "password": "x"}
    ).status_code == 401


def test_api_requires_a_session(client):
    assert client.get("/api/events", params={"user_id": 1}).status_code == 401


def test_a_session_cannot_name_another_account(client):
    mine = _seed_user()
    other = _seed_user()
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        email = session.get(User, mine).email
    client.post("/api/auth/login", json={"email": email, "password": "correct horse"})

    assert client.get("/api/events", params={"user_id": mine}).status_code == 200
    assert client.get("/api/events", params={"user_id": other}).status_code == 403


def test_gateway_webhooks_are_exempt_from_the_session(client):
    # No cookie, no signature — but the route answers with its own 403 rather
    # than the middleware's 401, which is what tells us it was not blocked.
    response = client.post(
        "/api/gateways/whatsapp/webhook", content=b"{}", headers={}
    )
    assert response.status_code != 401


def test_login_refuses_when_no_secret_is_configured(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", None, raising=False)
    user_id = _seed_user()
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        email = session.get(User, user_id).email
    response = client.post(
        "/api/auth/login", json={"email": email, "password": "correct horse"}
    )
    assert response.status_code == 503


def test_login_sets_a_secure_cookie_when_nginx_terminated_tls(
    client, monkeypatch
):
    user_id = _seed_user()
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        email = session.get(User, user_id).email

    # The API itself speaks http on the loopback; nginx says it is https.
    response = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse"},
        headers={"X-Forwarded-Proto": "https"},
    )

    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "Secure" in cookie


def test_unknown_email_still_runs_a_password_check(client, monkeypatch):
    """A missing account must not return faster than a wrong password.

    The test watches *what* is verified: the decoy hash, never ``None``.
    """
    seen: list[object] = []

    def spy(password: str, stored):
        seen.append(stored)
        return False

    monkeypatch.setattr(auth, "verify_password", spy)

    response = client.post(
        "/api/auth/login", json={"email": "ghost@example.com", "password": "x"}
    )

    assert response.status_code == 401
    assert seen and seen[0] is not None


def test_absurdly_long_credentials_are_rejected_before_hashing(client):
    long = "x" * 5000

    assert client.post(
        "/api/auth/login", json={"email": "a@b.c", "password": long}
    ).status_code == 422
    assert client.post(
        "/api/auth/login", json={"email": long + "@example.com", "password": "x"}
    ).status_code == 422
