"""A guarded path answers with the guard's own refusal body.

Kept as its own file because it is the regression test for a specific
development finding: an unauthenticated request answered 200, and the question
was whether the guard ran at all. Pinning the exact body (not just the status)
is what distinguishes "the guard refused" from "some route happened to 401".
"""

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
    not each thread a cookie through. These files test the login boundary, so
    they put the real implementation back. The originals are captured at import
    time, before conftest's patch runs.
    """
    from app import auth

    monkeypatch.setattr(auth, "session_user_id", _REAL_SESSION_USER_ID)
    monkeypatch.setattr(auth, "ensure_self", _REAL_ENSURE_SELF)




@pytest.mark.parametrize(
    "path",
    [
        "/api/auth/login-history?user_id=1",
        "/api/auth/me",
        "/api/memories?user_id=1",
    ],
)
def test_a_guarded_path_returns_the_guard_refusal(path):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as client:
        response = client.get(path)

    assert response.status_code == 401
    assert response.json() == {"detail": "not signed in"}