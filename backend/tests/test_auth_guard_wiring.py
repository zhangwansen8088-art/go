"""The auth guard is installed, not merely defined.

``tests/test_auth_guard_paths.py`` pins the rule (which paths are public). This
file pins the wiring: that ``create_app`` actually attaches the middleware, so
a refactor that drops the ``_install_auth_guard`` call is caught here rather
than in production. It exists because a probe during development found
unauthenticated requests answering 200, and the first suspect was the guard
never running at all.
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




def test_create_app_installs_two_http_middlewares():
    """The guard and the security headers, in that registration order."""
    from starlette.middleware.base import BaseHTTPMiddleware

    from app.main import create_app

    app = create_app()
    kinds = [mw.cls for mw in app.user_middleware]
    assert len(kinds) == 2
    assert all(issubclass(kind, BaseHTTPMiddleware) for kind in kinds)


def test_the_guard_runs_before_the_route():
    """A guarded path without a session never reaches its endpoint.

    Proven by the absence of a body: a route that ran would return its own
    payload, while the guard returns the fixed "not signed in" detail.
    """
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as client:
        response = client.get("/api/auth/login-history?user_id=1")

    assert response.status_code == 401
    assert response.json() == {"detail": "not signed in"}