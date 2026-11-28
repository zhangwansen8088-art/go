"""Gateway webhook endpoints: handshake, signature gate, idempotent delivery."""

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _secret() -> str:
    return "app-secret"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(_secret().encode(), body, hashlib.sha256).hexdigest()


def _seed(client, monkeypatch):
    email = f"gw-{uuid.uuid4().hex}@example.com"
    user = client.post("/api/users", json={"email": email}).json()
    source = client.post(
        "/api/data-sources",
        json={"user_id": user["id"], "kind": "whatsapp", "label": "WhatsApp"},
    ).json()

    from app.api import gateways

    monkeypatch.setattr(
        gateways,
        "_settings",
        lambda: SimpleNamespace(
            whatsapp_app_secret=_secret(),
            whatsapp_verify_token="verify-me",
            whatsapp_user_id=user["id"],
            whatsapp_source_id=source["id"],
            facebook_app_secret=None,
            facebook_verify_token=None,
            facebook_user_id=None,
            facebook_source_id=None,
            telegram_bot_token="bot-token",
            telegram_secret_token="tg-secret",
            telegram_user_id=user["id"],
            telegram_source_id=source["id"],
        ),
    )
    return user, source


def _whatsapp_body(text: str = "明天有空吗") -> bytes:
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [{"wa_id": "8521", "profile": {"name": "阿明"}}],
                            "messages": [
                                {
                                    "id": "wamid.1",
                                    "from": "8521",
                                    "timestamp": "1700000000",
                                    "type": "text",
                                    "text": {"body": text},
                                }
                            ],
                        }
                    }
                ]
            }
        ],
    }
    return json.dumps(payload).encode()


def test_handshake_echoes_the_challenge(client, monkeypatch):
    _seed(client, monkeypatch)
    response = client.get(
        "/api/gateways/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "verify-me",
            "hub.challenge": "challenge-123",
        },
    )
    assert response.status_code == 200
    assert response.text == "challenge-123"


def test_handshake_with_a_wrong_token_is_403(client, monkeypatch):
    _seed(client, monkeypatch)
    response = client.get(
        "/api/gateways/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "nope",
            "hub.challenge": "x",
        },
    )
    assert response.status_code == 403


def test_an_unconfigured_platform_is_404(client, monkeypatch):
    _seed(client, monkeypatch)
    response = client.get(
        "/api/gateways/facebook/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "x", "hub.challenge": "c"},
    )
    assert response.status_code == 404


def test_signed_delivery_stores_the_event_once(client, monkeypatch):
    user, source = _seed(client, monkeypatch)
    body = _whatsapp_body()

    first = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )
    assert first.status_code == 200
    assert first.json() == {"received": 1, "imported": 1}

    # Meta retries the same delivery: nothing new may be stored.
    again = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )
    assert again.json() == {"received": 1, "imported": 0}

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.task import Task

    with SessionLocal() as session:
        events = session.execute(
            select(Event).where(Event.source_id == source["id"])
        ).scalars().all()
        assert len(events) == 1
        assert events[0].sender == "8521"
        assert events[0].content == "明天有空吗"
        assert events[0].user_id == user["id"]
        # The delivery is queued for analysis exactly like an import.
        tasks = session.execute(
            select(func.count()).select_from(Task).where(
                Task.idempotency_key.like(f"event-analysis:{events[0].id}:%")
            )
        ).scalar_one()
        assert tasks == 1


def test_a_forged_signature_is_refused_and_writes_nothing(client, monkeypatch):
    _seed(client, monkeypatch)
    body = _whatsapp_body("伪造的消息")

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": "sha256=" + "0" * 64},
    )

    assert response.status_code == 403
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        count = session.execute(select(func.count()).select_from(Event)).scalar_one()
        assert count == 0


def test_non_message_payloads_are_accepted_and_ignored(client, monkeypatch):
    _seed(client, monkeypatch)
    body = json.dumps(
        {"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"statuses": []}}]}]}
    ).encode()

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )

    assert response.status_code == 200
    assert response.json() == {"received": 0, "imported": 0}


def test_image_message_is_stored_with_its_ocr_text(client, monkeypatch):
    user, source = _seed(client, monkeypatch)
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.img",
                                        "from": "8521",
                                        "timestamp": "1700000000",
                                        "type": "image",
                                        "image": {"id": "MEDIA-1"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    from app import ocr
    from app.gateways import meta

    monkeypatch.setattr(meta, "fetch_whatsapp_media", lambda media_id: b"jpeg-bytes")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        ocr,
        "recognize_with_confidence",
        lambda image, filename="image.jpg": ("今天下雨了", [95.0, 93.0]),
    )

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )

    assert response.json() == {"received": 1, "imported": 1}
    from app.db import SessionLocal
    from app.models.event import Event
    from sqlalchemy import select

    with SessionLocal() as session:
        event = session.execute(
            select(Event).where(Event.source_id == source["id"])
        ).scalars().one()
        assert event.content == "[图片] 今天下雨了"
        assert event.user_id == user["id"]


def test_image_message_is_skipped_when_ocr_is_off(client, monkeypatch):
    _seed(client, monkeypatch)
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.img",
                                        "from": "8521",
                                        "timestamp": "1700000000",
                                        "type": "image",
                                        "image": {"id": "MEDIA-1"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    from app import ocr

    monkeypatch.setattr(ocr, "is_enabled", lambda: False)

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )

    assert response.json() == {"received": 1, "imported": 0}
    from app.db import SessionLocal
    from app.models.event import Event
    from sqlalchemy import func, select

    with SessionLocal() as session:
        assert session.execute(select(func.count()).select_from(Event)).scalar_one() == 0


def test_voice_message_is_stored_with_its_transcript(client, monkeypatch):
    _seed(client, monkeypatch)
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.voice",
                                        "from": "8521",
                                        "timestamp": "1700000000",
                                        "type": "voice",
                                        "voice": {"id": "MEDIA-V"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    from app import asr
    from app.gateways import meta

    monkeypatch.setattr(meta, "fetch_whatsapp_media", lambda media_id: b"ogg-bytes")
    monkeypatch.setattr(asr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        asr, "transcribe_with_score", lambda data: ("明天三点见", 0.02)
    )

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )

    assert response.json() == {"received": 1, "imported": 1}
    from app.db import SessionLocal
    from app.models.event import Event
    from sqlalchemy import select

    with SessionLocal() as session:
        event = session.execute(select(Event)).scalars().one()
        assert event.content == "[语音] 明天三点见"


def test_voice_message_is_skipped_when_asr_is_off(client, monkeypatch):
    _seed(client, monkeypatch)
    body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "id": "wamid.voice",
                                        "from": "8521",
                                        "timestamp": "1700000000",
                                        "type": "voice",
                                        "voice": {"id": "MEDIA-V"},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()

    from app import asr

    monkeypatch.setattr(asr, "is_enabled", lambda: False)

    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )

    assert response.json() == {"received": 1, "imported": 0}


def _telegram_update(text: str = "明天见") -> bytes:
    return json.dumps(
        {
            "update_id": 1,
            "message": {
                "message_id": 5,
                "date": 1700000000,
                "from": {"id": 42, "first_name": "小明"},
                "chat": {"id": 42},
                "text": text,
            },
        }
    ).encode()


def _tg_headers(secret: str = "tg-secret") -> dict[str, str]:
    return {"X-Telegram-Bot-Api-Secret-Token": secret}


def test_telegram_delivery_requires_the_secret(client, monkeypatch):
    _seed(client, monkeypatch)
    body = _telegram_update()

    forged = client.post(
        "/api/gateways/telegram/webhook", content=body, headers=_tg_headers("nope")
    )
    assert forged.status_code == 403

    ok = client.post(
        "/api/gateways/telegram/webhook", content=body, headers=_tg_headers()
    )
    assert ok.status_code == 200
    assert ok.json() == {"received": 1, "imported": 1}


def test_telegram_redelivery_imports_nothing_new(client, monkeypatch):
    _seed(client, monkeypatch)
    body = _telegram_update()

    first = client.post(
        "/api/gateways/telegram/webhook", content=body, headers=_tg_headers()
    )
    again = client.post(
        "/api/gateways/telegram/webhook", content=body, headers=_tg_headers()
    )

    assert first.json()["imported"] == 1
    assert again.json()["imported"] == 0


def test_telegram_has_no_get_handshake(client, monkeypatch):
    _seed(client, monkeypatch)
    response = client.get(
        "/api/gateways/telegram/webhook",
        params={"hub.mode": "subscribe", "hub.verify_token": "tg-secret", "hub.challenge": "c"},
    )
    assert response.status_code == 404


def test_send_returns_502_when_the_platform_refuses(client, monkeypatch):
    _seed(client, monkeypatch)

    from app.gateways import meta

    def boom(to, text, account=None):
        raise RuntimeError("graph api me/messages returned 400")

    monkeypatch.setattr(meta, "send_whatsapp", boom)
    response = client.post(
        "/api/gateways/whatsapp/send", json={"to": "8521", "text": "在的"}
    )
    assert response.status_code == 502


def test_an_inbound_message_queues_one_notice_when_enabled(client, monkeypatch):
    _seed(client, monkeypatch)
    from app.config import settings

    monkeypatch.setattr(settings, "notify_enabled", True, raising=False)
    monkeypatch.setattr(settings, "notify_chat_id", "999", raising=False)

    body = _whatsapp_body()
    response = client.post(
        "/api/gateways/whatsapp/webhook",
        content=body,
        headers={"X-Hub-Signature-256": _sign(body)},
    )
    assert response.json()["imported"] == 1

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        count = session.execute(
            select(func.count())
            .select_from(Task)
            .where(Task.task_type == "inbound_notice")
        ).scalar_one()
    assert count == 1
