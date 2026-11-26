"""Model settings per account: stored encrypted, verified, and actually used.

The properties that matter:

* **No row means `.env`.** An account that never opened the console runs on the
  deployment's model exactly as before, and deploying this changes nothing.
* **The secret never comes back.** ``api_key`` follows the same rule as the
  channel credentials: set-flag and a `…tail` hint, never the value.
* **The account's row is what a call uses.** ``generate(..., user_id=N)`` must
  pick N's configuration, not the cached default — otherwise the console is a
  setting that does nothing.
* **A broken row must not silently fall back.** If an account configured a model
  and that row cannot be decrypted, the call fails rather than quietly billing
  somebody else's key.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _credential_key(monkeypatch):
    from cryptography.fernet import Fernet

    from app.config import settings

    monkeypatch.setattr(
        settings, "credential_key", Fernet.generate_key().decode(), raising=False
    )


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"ml-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


def test_saving_a_model_never_returns_the_key(client):
    user_id = _user()
    response = client.post(
        f"/api/models?user_id={user_id}",
        json={
            "user_id": user_id,
            "label": "我的 DeepSeek",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "api_credential": "sk-super-secret-key-1234",
            "max_tokens": 4096,
        },
    )

    assert response.status_code == 201
    assert "sk-super-secret-key-1234" not in response.text
    body = response.json()
    assert body["api_key_set"] is True
    assert body["api_key_hint"] == "…1234"
    assert body["model"] == "deepseek-flash"


def test_listing_models_never_returns_keys(client):
    user_id = _user()
    client.post(
        f"/api/models?user_id={user_id}",
        json={"user_id": user_id, "label": "a", "base_url": "https://x/v1",
              "model": "m", "api_credential": "sk-secret-9876"},
    )

    response = client.get(f"/api/models?user_id={user_id}")
    assert response.status_code == 200
    assert "sk-secret-9876" not in response.text


def test_an_unconfigured_account_reports_the_env_model(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "model_base_url", "https://env/v1", raising=False)
    monkeypatch.setattr(settings, "model_name", "env-model", raising=False)

    body = client.get(f"/api/models?user_id={_user()}").json()

    assert body["source"] == "env"
    assert body["model"] == "env-model"
    assert body["configured"] is True


def test_a_configured_account_reports_the_database(client):
    user_id = _user()
    client.post(
        f"/api/models?user_id={user_id}",
        json={"user_id": user_id, "label": "a", "base_url": "https://db/v1",
              "model": "db-model", "api_key": "k"},
    )

    body = client.get(f"/api/models?user_id={user_id}").json()
    assert body["source"] == "database"
    assert body["model"] == "db-model"


def test_omitting_the_key_leaves_it_alone(client):
    from app.channel_secrets import decrypt
    from app.db import SessionLocal
    from app.models.model_config import ModelConfig

    user_id = _user()
    key = "sk-keep-me-4321"
    client.post(
        f"/api/models?user_id={user_id}",
        json={"user_id": user_id, "label": "a", "base_url": "https://x/v1",
              "model": "m1", "api_credential": key},
    )
    row_id = client.get(f"/api/models?user_id={user_id}").json()["configs"][0]["id"]
    client.patch(
        f"/api/models/{row_id}?user_id={user_id}",
        json={"user_id": user_id, "model": "m2"},
    )

    with SessionLocal() as session:
        row = session.query(ModelConfig).one()
    assert decrypt(row.secret_blob) == key
    assert row.model == "m2"


def test_one_accounts_model_is_invisible_to_another(client):
    owner = _user()
    other = _user()
    client.post(
        f"/api/models?user_id={owner}",
        json={"user_id": owner, "label": "a", "base_url": "https://x/v1",
              "model": "m", "api_credential": "kkkk"},
    )

    body = client.get(f"/api/models?user_id={other}").json()
    assert body["source"] != "database"


# --------------------------------------------------------------------------
# what a model call actually uses
# --------------------------------------------------------------------------


def test_generate_picks_the_accounts_row_over_the_default(monkeypatch):
    """The console must be a setting that does something."""
    from app import model_gateway
    from app.config import settings
    from app.db import SessionLocal

    monkeypatch.setattr(settings, "model_base_url", "https://env/v1", raising=False)
    monkeypatch.setattr(settings, "model_name", "env-model", raising=False)

    user_id = _user()
    from app import models_registry

    with SessionLocal() as session:
        models_registry.save_model(
            session, user_id,
            {"label": "mine", "base_url": "https://db/v1",
             "model": "db-model", "api_key": "db-key", "max_tokens": 1234},
        )
        session.commit()

    built = []

    class _Fake:
        def __init__(self, **kwargs):
            built.append(kwargs)

        @classmethod
        def from_settings(cls, settings):
            # Only __init__ records, so "built once" stays one entry.
            return cls(base_url=settings.model_base_url, model=settings.model_name,
                       api_key=settings.model_api_key or "")

        def generate(self, system, user):
            return model_gateway.ModelResult("ok", "p", "m", 1, 2)

    monkeypatch.setattr(model_gateway, "Gateway", _Fake)

    model_gateway.generate("s", "u", user_id=user_id)

    assert built[-1]["base_url"] == "https://db/v1"
    assert built[-1]["model"] == "db-model"
    assert built[-1]["api_key"] == "db-key"


def test_generate_without_a_user_id_keeps_the_cached_default(monkeypatch):
    from app import model_gateway
    from app.config import settings

    monkeypatch.setattr(settings, "model_base_url", "https://env/v1", raising=False)
    monkeypatch.setattr(settings, "model_name", "env-model", raising=False)
    model_gateway._default_gateway = None
    model_gateway._user_gateways.clear()

    built = []

    class _Fake:
        def __init__(self, **kwargs):
            built.append(kwargs)

        @classmethod
        def from_settings(cls, settings):
            # Only __init__ records, so "built once" stays one entry.
            return cls(base_url=settings.model_base_url, model=settings.model_name,
                       api_key=settings.model_api_key or "")

        def generate(self, system, user):
            return model_gateway.ModelResult("ok", "p", "m", 1, 2)

    monkeypatch.setattr(model_gateway, "Gateway", _Fake)

    model_gateway.generate("s", "u")
    model_gateway.generate("s", "u")

    # The default is built once and reused.
    assert len(built) == 1
    assert built[0]["model"] == "env-model"


def test_an_account_with_no_row_uses_the_default(monkeypatch):
    from app import model_gateway
    from app.config import settings

    monkeypatch.setattr(settings, "model_base_url", "https://env/v1", raising=False)
    monkeypatch.setattr(settings, "model_name", "env-model", raising=False)
    model_gateway._default_gateway = None
    model_gateway._user_gateways.clear()

    built = []

    class _Fake:
        def __init__(self, **kwargs):
            built.append(kwargs)

        @classmethod
        def from_settings(cls, settings):
            # Only __init__ records, so "built once" stays one entry.
            return cls(base_url=settings.model_base_url, model=settings.model_name,
                       api_key=settings.model_api_key or "")

        def generate(self, system, user):
            return model_gateway.ModelResult("ok", "p", "m", 1, 2)

    monkeypatch.setattr(model_gateway, "Gateway", _Fake)

    model_gateway.generate("s", "u", user_id=_user())

    assert built[-1]["model"] == "env-model"

def test_saving_a_model_invalidates_the_cached_gateway(monkeypatch):
    """Otherwise a save looks like it did nothing: the next call would reuse
    the gateway built from the previous row."""
    from app import model_gateway

    class _Cached:
        closed = False

        def close(self):
            self.closed = True

    user_id = _user()
    cached = _Cached()
    model_gateway._user_gateways[user_id] = cached  # type: ignore[assignment]

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as client:
        client.post(
            f"/api/models?user_id={user_id}",
            json={"user_id": user_id, "label": "a", "base_url": "https://x/v1",
                  "model": "m"},
        )

    assert user_id not in model_gateway._user_gateways
    # The old client is closed, not merely dropped.
    assert cached.closed is True
