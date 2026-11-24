"""Multi-user: create an account with its first password, change your own.

The suite-wide bypass in ``conftest`` is turned off here, so every request
goes through the real cookie and the real password check.
"""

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


def _seed_user(password: str = "correct horse") -> tuple[int, str]:
    from app.db import SessionLocal
    from app.models.user import User

    email = f"multi-{uuid.uuid4().hex}@example.com"
    with SessionLocal() as session:
        user = User(email=email, password_hash=auth.hash_password(password))
        session.add(user)
        session.commit()
        return user.id, email


def _login(client, email: str, password: str):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_created_user_can_log_in_with_its_first_password(client):
    _, admin_email = _seed_user()
    assert _login(client, admin_email, "correct horse").status_code == 200

    new_email = f"new-{uuid.uuid4().hex}@example.com"
    response = client.post(
        "/api/users", json={"email": new_email, "password": "first-password"}
    )
    assert response.status_code == 201

    client.post("/api/auth/logout")
    assert _login(client, new_email, "first-password").status_code == 200


def test_created_user_without_password_cannot_log_in(client):
    _, admin_email = _seed_user()
    assert _login(client, admin_email, "correct horse").status_code == 200

    new_email = f"nopwd-{uuid.uuid4().hex}@example.com"
    assert client.post("/api/users", json={"email": new_email}).status_code == 201

    # No hash was set, so no password authenticates — the operator must run
    # ``python -m app.set_password`` for this account.
    assert _login(client, new_email, "").status_code == 401
    assert _login(client, new_email, "anything").status_code == 401


@pytest.mark.parametrize("password", ["", "short", "1234567"])
def test_create_user_rejects_short_password(client, password):
    _, admin_email = _seed_user()
    assert _login(client, admin_email, "correct horse").status_code == 200

    response = client.post(
        "/api/users",
        json={"email": f"short-{uuid.uuid4().hex}@example.com", "password": password},
    )
    assert response.status_code == 422


def test_list_users_never_exposes_password_hashes(client):
    _, admin_email = _seed_user()
    assert _login(client, admin_email, "correct horse").status_code == 200

    response = client.get("/api/users")
    assert response.status_code == 200
    users = response.json()["users"]
    assert any(u["email"] == admin_email for u in users)
    assert all("password_hash" not in u for u in users)


def test_change_own_password_switches_which_password_works(client):
    _, email = _seed_user()
    assert _login(client, email, "correct horse").status_code == 200

    response = client.post(
        "/api/auth/password",
        json={"old_password": "correct horse", "new_password": "new-password-1"},
    )
    assert response.status_code == 200

    client.post("/api/auth/logout")
    assert _login(client, email, "correct horse").status_code == 401
    assert _login(client, email, "new-password-1").status_code == 200


def test_change_password_rejects_wrong_old_password(client):
    _, email = _seed_user()
    assert _login(client, email, "correct horse").status_code == 200

    response = client.post(
        "/api/auth/password",
        json={"old_password": "not my password", "new_password": "new-password-1"},
    )
    assert response.status_code == 401

    client.post("/api/auth/logout")
    assert _login(client, email, "correct horse").status_code == 200


def test_change_password_rejects_short_new_password(client):
    _, email = _seed_user()
    assert _login(client, email, "correct horse").status_code == 200

    response = client.post(
        "/api/auth/password",
        json={"old_password": "correct horse", "new_password": "short"},
    )
    assert response.status_code == 422


def test_change_password_requires_login(client):
    response = client.post(
        "/api/auth/password",
        json={"old_password": "x", "new_password": "new-password-1"},
    )
    assert response.status_code == 401
