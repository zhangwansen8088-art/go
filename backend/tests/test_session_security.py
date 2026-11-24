"""Session hygiene: a password change ends other sessions; guessing is throttled.

Real cookie path (the suite-wide bypass is off), because the behaviour under
test is exactly what the bypass hides.
"""

import hashlib
import hmac
import time
import uuid

import pytest

from app import auth, login_limits

_REAL_SESSION_USER_ID = auth.session_user_id
_REAL_ENSURE_SELF = auth.ensure_self

SECRET = "test-secret-0123456789"


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch):
    monkeypatch.setattr(auth, "session_user_id", _REAL_SESSION_USER_ID)
    monkeypatch.setattr(auth, "ensure_self", _REAL_ENSURE_SELF)
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", SECRET, raising=False)
    login_limits.reset()
    yield
    login_limits.reset()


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

    email = f"sec-{uuid.uuid4().hex}@example.com"
    with SessionLocal() as session:
        session.add(User(email=email, password_hash=auth.hash_password(password)))
        session.commit()
    return email


def _login(client, email: str, password: str, ip: str = "203.0.113.9"):
    return client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers={"X-Real-IP": ip},
    )


def _v1_token(user_id: int) -> str:
    """A cookie minted by the previously deployed format."""
    expires = int(time.time()) + 3600
    payload = f"v1.{user_id}.{expires}"
    signature = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def test_password_change_ends_other_sessions(client):
    email = _seed_user()
    assert _login(client, email, "correct horse").status_code == 200
    old_cookie = client.cookies.get(auth.SESSION_COOKIE)

    response = client.post(
        "/api/auth/password",
        json={"old_password": "correct horse", "new_password": "new-password-1"},
    )
    assert response.status_code == 200
    new_cookie = client.cookies.get(auth.SESSION_COOKIE)
    assert new_cookie and new_cookie != old_cookie
    # The device that made the change stays signed in.
    assert client.get("/api/auth/me").status_code == 200

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(), cookies={auth.SESSION_COOKIE: old_cookie}) as other:
        assert other.get("/api/auth/me").status_code == 401


def test_legacy_v1_cookie_still_works_until_a_password_change(client):
    email = _seed_user()
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user_id = session.query(User).filter(User.email == email).one().id

    from fastapi.testclient import TestClient

    from app.main import create_app

    legacy = _v1_token(user_id)
    with TestClient(create_app(), cookies={auth.SESSION_COOKIE: legacy}) as old_client:
        assert old_client.get("/api/auth/me").status_code == 200

        changed = old_client.post(
            "/api/auth/password",
            json={"old_password": "correct horse", "new_password": "new-password-1"},
        )
        assert changed.status_code == 200

    # The legacy cookie belongs to the bumped generation and is now dead.
    with TestClient(create_app(), cookies={auth.SESSION_COOKIE: legacy}) as old_client:
        assert old_client.get("/api/auth/me").status_code == 401


def test_repeated_failures_are_throttled_even_with_the_right_password(client):
    email = _seed_user()
    for _ in range(login_limits.MAX_FAILURES):
        assert _login(client, email, "wrong").status_code == 401

    blocked = _login(client, email, "correct horse")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0
    # The password itself is still valid — only this client is being slowed.
    assert blocked.json()["detail"]


def test_throttling_is_per_client_address(client):
    email = _seed_user()
    for _ in range(login_limits.MAX_FAILURES):
        assert _login(client, email, "wrong", ip="198.51.100.7").status_code == 401

    assert _login(client, email, "wrong", ip="198.51.100.7").status_code == 429
    assert _login(client, email, "correct horse", ip="198.51.100.8").status_code == 200


def test_a_successful_login_clears_the_failure_count(client):
    email = _seed_user()
    for _ in range(login_limits.MAX_FAILURES - 1):
        assert _login(client, email, "wrong").status_code == 401
    assert _login(client, email, "correct horse").status_code == 200

    # A fresh budget: four more failures must still leave room for a success.
    for _ in range(login_limits.MAX_FAILURES - 1):
        assert _login(client, email, "wrong").status_code == 401
    assert _login(client, email, "correct horse").status_code == 200


def test_operator_password_reset_also_ends_sessions(client):
    from app.db import SessionLocal
    from app.models.user import User

    email = _seed_user()
    assert _login(client, email, "correct horse").status_code == 200
    old_cookie = client.cookies.get(auth.SESSION_COOKIE)

    with SessionLocal() as session:
        user = session.query(User).filter(User.email == email).one()
        user.password_hash = auth.hash_password("operator-set-1")
        user.session_version += 1
        session.commit()

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(), cookies={auth.SESSION_COOKIE: old_cookie}) as other:
        assert other.get("/api/auth/me").status_code == 401
