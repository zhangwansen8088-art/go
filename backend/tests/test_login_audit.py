"""Login history: who signed in, from where, and who failed to.

Two things this must get right, and both come from the same risk:

* **A failed attempt is recorded even when the account does not exist.** The
  login response deliberately does not distinguish "no such email" from "wrong
  password", but the log must — otherwise a spray against real addresses looks
  identical to noise against fake ones.
* **No password ever reaches the log.** The row records the outcome, the IP and
  the user agent; never the submitted password, and never the derived hash.

The public read endpoint is per-account and requires a login, because the
history of one account is exactly what an attacker would want to read.
"""

import uuid
from datetime import datetime, timezone

import pytest

from app import auth as _auth

_REAL_SESSION_USER_ID = _auth.session_user_id
_REAL_ENSURE_SELF = _auth.ensure_self


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch):
    """Undo the session-wide "every request is signed in" stub.

    ``tests/conftest.py`` replaces ``session_user_id`` so the business tests do
    not each thread a cookie through. This file tests the login boundary, so it
    puts the real implementation back — otherwise "needs a login" can never be
    observed. The originals are captured at import time, before conftest's
    patch runs.
    """
    from app import auth

    monkeypatch.setattr(auth, "session_user_id", _REAL_SESSION_USER_ID)
    monkeypatch.setattr(auth, "ensure_self", _REAL_ENSURE_SELF)


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _auth_configured(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auth_secret", "x" * 40, raising=False)


def _user(password: str = "correct horse battery") -> tuple[int, str]:
    from app import auth
    from app.db import SessionLocal
    from app.models.user import User

    email = f"audit-{uuid.uuid4().hex}@example.com"
    with SessionLocal() as session:
        user = User(email=email, password_hash=auth.hash_password(password))
        session.add(user)
        session.commit()
        return user.id, email


def _fresh_client():
    """An independent client with its own cookie jar."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    return TestClient(create_app())


def _rows() -> list:
    from app.db import SessionLocal
    from app.models.login_attempt import LoginAttempt

    with SessionLocal() as session:
        return (
            session.query(LoginAttempt)
            .order_by(LoginAttempt.id)
            .all()
        )


def test_a_successful_login_is_recorded(client):
    user_id, email = _user()

    response = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
        headers={"x-real-ip": "203.0.113.9", "user-agent": "pytest/1.0"},
    )

    assert response.status_code == 200
    rows = _rows()
    assert len(rows) == 1
    assert rows[0].email == email
    assert rows[0].success is True
    assert rows[0].ip == "203.0.113.9"
    assert rows[0].user_agent == "pytest/1.0"


def test_a_wrong_password_is_recorded_as_a_failure(client):
    _user_id, email = _user()

    client.post(
        "/api/auth/login",
        json={"email": email, "password": "wrong"},
        headers={"x-real-ip": "198.51.100.7"},
    )

    rows = _rows()
    assert len(rows) == 1
    assert rows[0].success is False
    assert rows[0].ip == "198.51.100.7"


def test_an_unknown_email_is_recorded_too(client):
    """Otherwise a spray against real addresses is invisible in the log."""
    client.post(
        "/api/auth/login",
        json={"email": "nobody@example.com", "password": "x"},
        headers={"x-real-ip": "192.0.2.44"},
    )

    rows = _rows()
    assert len(rows) == 1
    assert rows[0].email == "nobody@example.com"
    assert rows[0].success is False
    assert rows[0].user_id is None


def test_the_password_never_reaches_the_row(client):
    _user_id, email = _user()
    secret = "correct horse battery"

    client.post("/api/auth/login", json={"email": email, "password": secret})
    client.post("/api/auth/login", json={"email": email, "password": "guess-me-12345"})

    from app.models.login_attempt import LoginAttempt

    columns = {c.name for c in LoginAttempt.__table__.columns}
    # There is no column that could hold submitted text at all — the strongest
    # form of this guarantee.
    assert not any("password" in name for name in columns)
    for row in _rows():
        assert secret not in str(row.__dict__)


def test_a_blocked_attempt_is_not_logged_as_a_credential_failure(client):
    """A 429 is a rate limit, not a wrong password: counting it would inflate
    the failure graph and hide the real spray."""
    _user_id, email = _user()

    from app import login_limits

    for _ in range(login_limits.MAX_FAILURES):
        login_limits.record_failure("203.0.113.200")

    before = len(_rows())
    response = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
        headers={"x-real-ip": "203.0.113.200"},
    )

    assert response.status_code == 429
    assert len(_rows()) == before


def test_the_history_endpoint_needs_a_login(client):
    response = client.get("/api/auth/login-history?user_id=1")
    assert response.status_code == 401


def test_the_history_endpoint_shows_only_my_attempts(client):
    me_id, email = _user()
    other_id, other_email = _user()

    # Two attempts for me, from two addresses, then a login as someone else in
    # a *separate* client — the same TestClient would have replaced my cookie.
    client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
        headers={"x-real-ip": "203.0.113.9"},
    )
    client.post(
        "/api/auth/login",
        json={"email": email, "password": "wrong"},
        headers={"x-real-ip": "198.51.100.3"},
    )
    with _fresh_client() as other:
        other.post(
            "/api/auth/login",
            json={"email": other_email, "password": "correct horse battery"},
            headers={"x-real-ip": "192.0.2.99"},
        )

    # Sign back in as me so the request carries my cookie, not the other's.
    client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
        headers={"x-real-ip": "203.0.113.9"},
    )

    response = client.get(f"/api/auth/login-history?user_id={me_id}")

    assert response.status_code == 200
    body = response.json()
    ips = [row["ip"] for row in body["attempts"]]
    # Only my addresses — the other account's 192.0.2.99 must not appear.
    assert set(ips) == {"203.0.113.9", "198.51.100.3"}
    assert "192.0.2.99" not in ips


def test_someone_elses_history_is_refused(client):
    """The middleware refuses a request that names another account (403),
    which is earlier and stricter than the endpoint's own 404. Either way the
    history never reaches a caller who is not its owner."""
    me_id, email = _user()
    other_id, _ = _user()

    client.post(
        "/api/auth/login", json={"email": email, "password": "correct horse battery"}
    )

    response = client.get(f"/api/auth/login-history?user_id={other_id}")
    assert response.status_code in (403, 404)


def test_the_user_agent_is_bounded(client):
    """An unbounded header would let a caller push megabytes into the table."""
    _user_id, email = _user()

    client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
        headers={"user-agent": "A" * 5000},
    )

    row = _rows()[0]
    assert row.user_agent is not None
    assert len(row.user_agent) <= 400

def test_the_public_paths_do_not_swallow_longer_routes(client):
    """A prefix match would publish every route sharing the first characters.

    ``/api/auth/login-history`` starts with ``/api/auth/login``; when the guard
    matched by prefix, it answered 200 to an unauthenticated caller. The rule is
    exact paths for the auth routes, prefixes only where the whole subtree is
    public.
    """
    for path in (
        "/api/auth/login-history?user_id=1",
        "/api/auth/me",
        "/api/memories?user_id=1",
        "/api/contacts?user_id=1",
    ):
        response = client.get(path)
        assert response.status_code == 401, f"{path} answered {response.status_code}"


def test_login_still_works_without_a_session(client):
    """The tightening must not have closed the one route that must stay open."""
    _user_id, email = _user()
    response = client.post(
        "/api/auth/login",
        json={"email": email, "password": "correct horse battery"},
    )
    assert response.status_code == 200
