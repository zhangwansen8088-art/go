"""Estimated spend, when the operator has told us the token prices."""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed_calls() -> int:
    from app.db import SessionLocal
    from app.models.model_call import ModelCall
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"cost-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        now = datetime.now(timezone.utc)
        session.add_all(
            [
                ModelCall(
                    user_id=user.id,
                    task_type="event_analysis",
                    provider="p",
                    model="m",
                    input_tokens=1_000_000,
                    output_tokens=500_000,
                    created_at=now,
                ),
                ModelCall(
                    user_id=user.id,
                    task_type="reply_generation",
                    provider="p",
                    model="m",
                    input_tokens=200_000,
                    output_tokens=100_000,
                    created_at=now,
                ),
            ]
        )
        session.commit()
        return user.id


def _range():
    today = datetime.now(timezone.utc).date().isoformat()
    return f"from={today}&to={today}"


def test_cost_is_computed_from_the_configured_prices(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "model_input_price_per_m", 1.0, raising=False)
    monkeypatch.setattr(settings, "model_output_price_per_m", 4.0, raising=False)
    monkeypatch.setattr(settings, "model_price_currency", "USD", raising=False)
    user_id = _seed_calls()

    body = client.get(f"/api/usage?user_id={user_id}&{_range()}").json()

    # 1.2M input * 1.0 + 0.6M output * 4.0 = 1.2 + 2.4 = 3.6
    assert body["estimated_cost"] == pytest.approx(3.6, abs=1e-6)
    assert body["pricing"]["input_per_m"] == 1.0
    assert body["pricing"]["currency"] == "USD"


def test_no_cost_without_configured_prices(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "model_input_price_per_m", None, raising=False)
    monkeypatch.setattr(settings, "model_output_price_per_m", None, raising=False)
    user_id = _seed_calls()

    body = client.get(f"/api/usage?user_id={user_id}&{_range()}").json()

    assert body["estimated_cost"] is None
    assert body["pricing"] is None
