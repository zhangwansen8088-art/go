"""The auth guard's public-path rule, pinned where the bypass was found.

The guard used to match ``/api/auth/login`` by prefix, which also published
``/api/auth/login-history`` — an account's sign-in history, readable by anyone
who asked. These tests describe the rule the guard must keep: exact paths for
the auth routes, prefixes only where the entire subtree is public.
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




def test_only_the_exact_auth_routes_are_public():
    from app.main import _PUBLIC_API_PATHS

    assert _PUBLIC_API_PATHS == frozenset({"/api/auth/login", "/api/auth/logout"})


def test_a_longer_auth_path_is_not_public():
    from app.main import _is_public

    assert _is_public("/api/auth/login") is True
    assert _is_public("/api/auth/logout") is True
    # The bypass: these share the prefix and must stay behind the guard.
    assert _is_public("/api/auth/login-history") is False
    assert _is_public("/api/auth/logout-all") is False
    assert _is_public("/api/auth/me") is False
    assert _is_public("/api/auth/password") is False


def test_the_gateway_subtree_stays_public():
    """Webhooks authenticate by signature, and everything under them is one
    surface — that is why this one is a genuine prefix."""
    from app.main import _is_public

    assert _is_public("/api/gateways/telegram/webhook") is True
    assert _is_public("/api/gateways/whatsapp/webhook") is True


def test_unauthenticated_calls_to_the_guarded_routes_are_refused():
    """End to end, with the real session lookup restored: the conftest stub
    that signs every test request in is exactly what would hide this."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as client:
        for path in (
            "/api/auth/login-history?user_id=1",
            "/api/auth/logout-all",
            "/api/memories?user_id=1",
            "/api/contacts?user_id=1",
        ):
            response = client.get(path) if path.startswith(("/api/auth/login-history", "/api/memories", "/api/contacts")) else client.post(path)
            assert response.status_code == 401, f"{path} answered {response.status_code}"