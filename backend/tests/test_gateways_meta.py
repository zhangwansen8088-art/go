"""Unit tests for the Meta gateway parsing and signature checks.

The webhook is a security boundary: a forged POST would let anyone inject
"messages" into a user's data. Signature verification is therefore tested with
a real HMAC, not a mock of it.
"""

import hashlib
import hmac
import json
from datetime import datetime, timezone

import httpx
import pytest

from app.gateways import meta


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_signature_accepts_a_correct_hmac():
    body = b'{"object":"page"}'
    assert meta.verify_signature(body, _sign("s3cret", body), "s3cret")


def test_signature_rejects_a_forged_or_missing_header():
    body = b'{"object":"page"}'
    assert not meta.verify_signature(body, _sign("other", body), "s3cret")
    assert not meta.verify_signature(body, None, "s3cret")
    assert not meta.verify_signature(body, "sha1=abc", "s3cret")
    assert not meta.verify_signature(body, _sign("s3cret", body), "")


def test_whatsapp_payload_yields_a_text_message():
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "contacts": [
                                {"wa_id": "8521234", "profile": {"name": "阿明"}}
                            ],
                            "messages": [
                                {
                                    "id": "wamid.1",
                                    "from": "8521234",
                                    "timestamp": "1700000000",
                                    "type": "text",
                                    "text": {"body": "  明天有空吗  "},
                                }
                            ],
                        }
                    }
                ]
            }
        ],
    }
    found = meta.parse_whatsapp(payload)
    assert len(found) == 1
    message = found[0]
    assert message.sender_id == "8521234"
    assert message.sender_name == "阿明"
    assert message.text == "明天有空吗"
    assert message.platform_message_id == "wamid.1"
    assert message.happened_at == datetime.fromtimestamp(1700000000, tz=timezone.utc)


def test_whatsapp_payload_skips_media_and_status_updates():
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {"id": "a", "from": "1", "type": "image"},
                                {"id": "b", "from": "1", "type": "text", "text": {}},
                            ],
                            "statuses": [{"id": "c", "status": "read"}],
                        }
                    }
                ]
            }
        ],
    }
    assert meta.parse_whatsapp(payload) == []


def test_whatsapp_image_message_keeps_its_media_id():
    payload = {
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
                                    "image": {"id": "MEDIA-1", "mime_type": "image/jpeg"},
                                }
                            ]
                        }
                    }
                ]
            }
        ],
    }
    found = meta.parse_whatsapp(payload)
    assert len(found) == 1
    assert found[0].kind == "image"
    assert found[0].media_id == "MEDIA-1"
    assert found[0].text == ""


def test_messenger_payload_skips_echoes():
    payload = {
        "object": "page",
        "entry": [
            {
                "messaging": [
                    {
                        "sender": {"id": "psid-1"},
                        "timestamp": 1700000000000,
                        "message": {"mid": "m1", "text": "在吗"},
                    },
                    {
                        "sender": {"id": "page-1"},
                        "timestamp": 1700000000001,
                        "message": {
                            "mid": "m2",
                            "text": "在的",
                            "is_echo": True,
                        },
                    },
                ]
            }
        ],
    }
    found = meta.parse_messenger(payload)
    assert [m.text for m in found] == ["在吗"]
    assert found[0].sender_id == "psid-1"
    assert found[0].happened_at == datetime.fromtimestamp(
        1700000000, tz=timezone.utc
    )


def test_whatsapp_voice_message_keeps_its_media_id():
    payload = {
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
                                    "voice": {"id": "MEDIA-V", "mime_type": "audio/ogg"},
                                }
                            ]
                        }
                    }
                ]
            }
        ],
    }
    found = meta.parse_whatsapp(payload)
    assert len(found) == 1
    assert found[0].kind == "audio"
    assert found[0].media_id == "MEDIA-V"


def test_messenger_audio_attachment_yields_an_audio_message():
    payload = {
        "object": "page",
        "entry": [
            {
                "messaging": [
                    {
                        "sender": {"id": "psid-1"},
                        "timestamp": 1700000000000,
                        "message": {
                            "mid": "m-voice",
                            "attachments": [
                                {
                                    "type": "audio",
                                    "payload": {"url": "https://cdn.example/voice.mp4"},
                                }
                            ],
                        },
                    }
                ]
            }
        ],
    }
    found = meta.parse_messenger(payload)
    assert len(found) == 1
    assert found[0].kind == "audio"
    assert found[0].media_url == "https://cdn.example/voice.mp4"


def test_wrong_object_type_is_not_parsed():
    assert meta.parse_whatsapp({"object": "page"}) == []
    assert meta.parse_messenger({"object": "whatsapp_business_account"}) == []


def test_unparseable_body_is_empty_not_an_exception():
    assert meta.parse_payload("whatsapp", b"not json") == []
    assert meta.parse_payload("whatsapp", b'"a string"') == []
    assert meta.parse_payload("telegram", b"{}") == []


def _fake_settings():
    from types import SimpleNamespace

    return SimpleNamespace(
        whatsapp_phone_number_id="123",
        whatsapp_access_token="tok",
        facebook_page_access_token="tok",
    )


def test_send_raises_on_a_graph_error(monkeypatch):
    monkeypatch.setattr(meta, "_settings", _fake_settings)
    monkeypatch.setattr(
        meta.httpx,
        "post",
        lambda *a, **k: httpx.Response(400, text="bad"),
    )
    with pytest.raises(RuntimeError):
        meta.send_messenger("psid-1", "hi")


def test_send_posts_the_expected_messenger_payload(monkeypatch):
    monkeypatch.setattr(meta, "_settings", _fake_settings)
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json={"message_id": "x"})

    monkeypatch.setattr(meta.httpx, "post", fake_post)
    meta.send_messenger("psid-1", "hi")
    assert captured["url"].endswith("/me/messages")
    assert captured["json"]["recipient"] == {"id": "psid-1"}
    assert captured["json"]["message"] == {"text": "hi"}
