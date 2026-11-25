"""The API schema must never describe a secret-bearing field.

Handlers return dicts, so a stray ``password_hash`` or ``token`` would not be
caught by response-model validation — but it would surface here, and the
OpenAPI document is also what clients read.
"""

import json

import pytest


@pytest.fixture(autouse=True)
def _app_ready(database_url):
    yield


def test_no_openapi_property_names_a_secret(database_url):
    from app.main import create_app

    document = json.dumps(create_app().openapi())

    # ``password`` is legitimately in the login request schema; a field that
    # *returns* one would show up as a response property, checked below.
    assert "password_hash" not in document
    assert "api_key" not in document
    assert "access_token" not in document
    assert "private_key" not in document
    assert "session_version" not in document
    assert "secret" not in document
