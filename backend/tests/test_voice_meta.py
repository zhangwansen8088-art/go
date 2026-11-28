"""A voice note recorded in the console reaches WhatsApp and Messenger.

Both platforms work like the image path already did: the bytes are uploaded
first and referenced by id. Neither takes Ogg/Opus as a voice *message*, so the
container the Telegram path produces is not what these two want:

* WhatsApp accepts audio/aac, audio/mp4, audio/mpeg, audio/amr — and Ogg only
  when the codec is Opus.
* Messenger accepts the same MP3/AAC family.

So a recording is asked for in the format the target actually plays. Asking the
sidecar for MP3 is what makes the note openable on the other end; sending Ogg
to WhatsApp succeeds and produces audio the recipient's phone may not play.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def http(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as t:
        yield t


WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 32
MP3 = b"ID3" + b"\x00" * 32
OGG = b"OggS" + b"\x00" * 32


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"wv-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _wire_whatsapp(monkeypatch, user_id: int):
    from app.config import settings
    from app.gateways import meta

    for key, value in {
        "whatsapp_access_token": "w",
        "whatsapp_phone_number_id": "p",
        "whatsapp_verify_token": "v",
        "whatsapp_app_secret": "a",
        "whatsapp_user_id": user_id,
    }.items():
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(settings, "video_base_url", "http://video:8792", raising=False)

    sent = []
    monkeypatch.setattr(
        meta, "_upload_whatsapp_media", lambda data, mime, token, pid=None: sent.append(("upload", data, mime)) or "mid"
    )
    monkeypatch.setattr(
        meta, "_post_graph", lambda path, payload, token: sent.append(("send", payload)) or {"ok": True}
    )
    return sent


def _wire_messenger(monkeypatch, user_id: int):
    from app.config import settings
    from app.gateways import meta

    for key, value in {
        "facebook_page_access_token": "f",
        "facebook_verify_token": "fv",
        "facebook_app_secret": "fa",
        "facebook_user_id": user_id,
    }.items():
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(settings, "video_base_url", "http://video:8792", raising=False)

    sent = []
    monkeypatch.setattr(
        meta,
        "_upload_messenger_audio",
        lambda data, mime, token: sent.append(("upload", data, mime)) or {"attachment_id": "aid"},
    )
    return sent


def _stub_storage(monkeypatch):
    from app import media_store

    monkeypatch.setattr(
        media_store,
        "put_media",
        lambda uid, ext, data, ctype: media_store.MediaRef(
            bucket="media", key=f"{uid}/{ext}", content_type=ctype, size=len(data)
        ),
    )


def _stub_transcode(monkeypatch, out: bytes = MP3):
    import httpx

    monkeypatch.setattr(httpx, "post", lambda *a, **kw: _Resp(200, out))


class _Resp:
    def __init__(self, status, content):
        self.status_code = status
        self.content = content

    def json(self):
        return {"ok": True}


def _row():
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).first()


def _post(http, platform: str, user_id: int, data: bytes = WEBM):
    return http.post(
        f"/api/gateways/{platform}/send-voice",
        data={"to": "5511999999999", "user_id": str(user_id)},
        files={"voice": ("note.webm", data, "audio/webm")},
    )


def test_whatsapp_uploads_the_recording_and_sends_it_by_id(http, monkeypatch):
    user_id = _user()
    sent = _wire_whatsapp(monkeypatch, user_id)
    _stub_storage(monkeypatch)
    _stub_transcode(monkeypatch)

    response = _post(http, "whatsapp", user_id)

    assert response.status_code == 200
    kinds = [s[0] for s in sent]
    assert kinds == ["upload", "send"], sent
    assert sent[1][1]["type"] == "audio"
    assert sent[1][1]["audio"]["id"] == "mid"


def test_whatsapp_is_given_mp3_or_ogg_but_not_webm(http, monkeypatch):
    """WebM is not on WhatsApp's accepted audio list; uploading it would
    succeed and produce audio the recipient cannot open."""
    user_id = _user()
    sent = _wire_whatsapp(monkeypatch, user_id)
    _stub_storage(monkeypatch)
    _stub_transcode(monkeypatch)

    _post(http, "whatsapp", user_id)

    mime = sent[0][2]
    assert mime in ("audio/mpeg", "audio/ogg", "audio/mp4", "audio/aac"), mime


def test_messenger_uploads_then_attaches(http, monkeypatch):
    user_id = _user()
    sent = _wire_messenger(monkeypatch, user_id)
    _stub_storage(monkeypatch)
    _stub_transcode(monkeypatch)

    response = _post(http, "facebook", user_id)

    assert response.status_code == 200
    assert sent and sent[0][0] == "upload"


def test_a_whatsapp_voice_note_is_recorded(http, monkeypatch):
    user_id = _user()
    _wire_whatsapp(monkeypatch, user_id)
    _stub_storage(monkeypatch)
    _stub_transcode(monkeypatch)

    _post(http, "whatsapp", user_id)

    row = _row()
    assert row.status == "sent"
    assert row.content == "（语音）"
    assert row.platform == "whatsapp"


def test_whatsapp_failure_is_recorded(http, monkeypatch):
    user_id = _user()
    from app.gateways import meta

    _wire_whatsapp(monkeypatch, user_id)
    _stub_storage(monkeypatch)
    _stub_transcode(monkeypatch)

    def boom(*a, **kw):
        raise RuntimeError("graph api returned 131047")

    monkeypatch.setattr(meta, "_post_graph", boom)

    response = _post(http, "whatsapp", user_id)

    assert response.status_code == 502
    row = _row()
    assert row.status == "failed"
    assert "131047" in (row.error or "")


def test_an_unreachable_transcoder_still_sends_something(http, monkeypatch):
    """No MP3 conversion available must not turn into no message."""
    user_id = _user()
    sent = _wire_whatsapp(monkeypatch, user_id)
    _stub_storage(monkeypatch)

    import httpx

    def refused(*a, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "post", refused)

    response = _post(http, "whatsapp", user_id)

    assert response.status_code == 200
    assert sent and sent[0][0] == "upload"


def test_the_messenger_upload_asks_for_a_reusable_attachment(monkeypatch):
    """Without payload.is_reusable Meta answers 400 "(#-1) internal error"
    (subcode 2018012), which says nothing about the missing flag. Pinning the
    flag here means a future tidy-up of the payload cannot silently reintroduce
    that opaque failure."""
    import json as _json

    import httpx

    from app.gateways import meta

    seen = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"attachment_id": "aid"}

    def fake_post(url, params=None, data=None, files=None, **kw):
        seen["data"] = data
        seen["files"] = files
        return _Resp()

    monkeypatch.setattr(httpx, "post", fake_post)

    meta._upload_messenger_audio(b"ID3" + b"\x00" * 32, "audio/mpeg", "tok")

    payload = _json.loads(seen["data"]["message"])
    assert payload["attachment"]["payload"]["is_reusable"] is True
    assert seen["files"]["filedata"][0].endswith(".mp3")
