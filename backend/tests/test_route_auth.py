"""Every /api route outside the public whitelist demands a session.

Adding a route and forgetting the middleware exemption is a one-line mistake
with a whole-account blast radius; this walks the real route table so a new
endpoint cannot ship unguarded.
"""

import re

import pytest

from app import auth

#: Captured before conftest's autouse bypass replaces them.
_REAL_SESSION_USER_ID = auth.session_user_id
_REAL_ENSURE_SELF = auth.ensure_self

#: Must match app.main._PUBLIC_API_PREFIXES: login/logout and the platform
#: webhooks, which authenticate by signature instead of a cookie.
PUBLIC_PREFIXES = ("/api/auth/login", "/api/auth/logout", "/api/gateways/")


@pytest.fixture(autouse=True)
def _real_auth(monkeypatch, database_url):
    from app.config import settings

    monkeypatch.setattr(auth, "session_user_id", _REAL_SESSION_USER_ID)
    monkeypatch.setattr(auth, "ensure_self", _REAL_ENSURE_SELF)
    monkeypatch.setattr(settings, "auth_secret", "test-secret-0123456789", raising=False)


@pytest.fixture
def client(database_url):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def test_every_non_public_api_route_answers_401_without_a_cookie(client):
    from app import auth
    from app.main import create_app

    # openapi() carries the full templated paths; the route table itself now
    # holds lazily-included routers whose paths are relative.
    schema = create_app().openapi()
    checked = 0
    for path, operations in schema["paths"].items():
        if not path.startswith("/api/"):
            continue
        if any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES):
            continue
        methods = [m.upper() for m in operations if m.lower() != "parameters"]
        if not methods:
            continue
        # Path parameters take a harmless placeholder; middleware answers
        # before any handler could see it.
        concrete = re.sub(r"\{[^}]+\}", "1", path)
        response = client.request(methods[0], concrete)
        assert response.status_code == 401, (methods[0], path, response.status_code)
        checked += 1

    assert checked >= 20  # the table really was walked
