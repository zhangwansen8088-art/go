"""System status: what the deployment has switched on, without the secrets."""

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def test_status_reports_configured_gateways_and_features(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "SUPERSECRET", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_source_id", 1, raising=False)
    monkeypatch.setattr(settings, "whatsapp_app_secret", None, raising=False)
    monkeypatch.setattr(settings, "digest_enabled", True, raising=False)
    monkeypatch.setattr(settings, "digest_hour", 21, raising=False)
    monkeypatch.setattr(settings, "digest_chat_id", "999", raising=False)
    monkeypatch.setattr(settings, "notify_enabled", True, raising=False)
    monkeypatch.setattr(settings, "notify_chat_id", "999", raising=False)
    monkeypatch.setattr(settings, "notify_quiet_start", 23, raising=False)
    monkeypatch.setattr(settings, "notify_quiet_end", 8, raising=False)

    response = client.get("/api/system-status?user_id=1")
    assert response.status_code == 200
    body = response.json()

    assert body["gateways"]["telegram"]["configured"] is True
    assert body["gateways"]["whatsapp"]["configured"] is False
    assert body["digest"]["enabled"] is True
    assert body["digest"]["hour"] == 21
    assert body["notify"]["enabled"] is True
    assert body["notify"]["quiet"] == "23-8"

    # Tokens and chat ids are configuration secrets; the status is not the
    # place for them.
    assert "SUPERSECRET" not in repr(body)
    assert "999" not in repr(body)

def test_status_counts_recent_failed_tasks(client, monkeypatch):
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        session.add_all(
            [
                Task(
                    task_type="event_analysis",
                    idempotency_key="fail-1",
                    payload={},
                    status="failed",
                    error="provider returned 500",
                    finished_at=datetime.now(timezone.utc),
                ),
                Task(
                    task_type="event_analysis",
                    idempotency_key="ok-1",
                    payload={},
                    status="succeeded",
                    finished_at=datetime.now(timezone.utc),
                ),
            ]
        )
        session.commit()

    body = client.get("/api/system-status?user_id=1").json()

    assert body["tasks"]["failed_24h"] >= 1
    assert "provider returned 500" in (body["tasks"]["last_error"] or "")


def test_status_reports_the_media_sidecars(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "ocr_base_url", "http://ocr:8790", raising=False)
    monkeypatch.setattr(settings, "asr_base_url", None, raising=False)

    body = client.get("/api/system-status?user_id=1").json()

    assert body["media"]["ocr"] is True
    assert body["media"]["asr"] is False
