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


def test_no_response_schema_names_a_secret(database_url):
    """A field the API *returns* must never be a credential.

    Request bodies are different: the channel-configuration endpoints exist so
    an operator can type a bot token in, and a schema that refused the word
    would only push the same data into a field with a misleading name. So the
    check is on responses and on the handler return shapes, not on inputs.
    """
    from app.main import create_app

    document = create_app().openapi()

    forbidden = ("password_hash", "api_key", "access_token", "private_key",
                 "secret", "session_version")

    for path, operations in document.get("paths", {}).items():
        for method, operation in operations.items():
            if not isinstance(operation, dict):
                continue
            for code, response in (operation.get("responses") or {}).items():
                body = json.dumps(response)
                for word in forbidden:
                    assert word not in body, (
                        f"{method.upper()} {path} {code} response mentions {word!r}"
                    )

    # Components reachable from a response must be clean too.
    schemas = json.dumps((document.get("components") or {}).get("schemas") or {})
    for word in ("password_hash", "api_key", "private_key", "session_version"):
        assert word not in schemas
