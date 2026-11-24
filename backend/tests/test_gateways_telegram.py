"""Telegram gateway parsing, secret check and send."""

from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.gateways import telegram


def _fake_settings(**over):
    base = dict(telegram_bot_token="T", telegram_secret_token="S")
    base.update(over)
    return SimpleNamespace(**base)


def _update(**message) -> dict:
    body = {
        "update_id": 1,
        "message": {
            "message_id": 10,
            "date": 1700000000,
            "from": {"id": 42, "first_name": "小明", "last_name": "王"},
            "chat": {"id": 42},
        },
    }
    body["message"].update(message)
    return body


def test_text_update_is_parsed():
    found = telegram.parse_update(_update(text="  明天见  "))
    assert len(found) == 1
    message = found[0]
    assert message.sender_id == "42"
    assert message.sender_name == "小明 王"
    assert message.text == "明天见"
    assert message.happened_at == datetime.fromtimestamp(1700000000, tz=timezone.utc)


def test_voice_update_carries_the_file_id():
    found = telegram.parse_update(_update(voice={"file_id": "FILE-V"}))
    assert len(found) == 1
    assert found[0].kind == "audio"
    assert found[0].media_id == "FILE-V"


def test_photo_update_uses_the_largest_size():
    found = telegram.parse_update(
        _update(photo=[{"file_id": "small"}, {"file_id": "big"}])
    )
    assert len(found) == 1
    assert found[0].kind == "image"
    assert found[0].media_id == "big"


def test_bot_commands_are_not_stored_as_conversation():
    """`/new`, `/start`, `/compact` are control messages, not conversation.

    A real run stored `/compact` as an event and spent a model call analysing
    it. Commands have no meaning to distil, so they are dropped here.
    """
    assert telegram.parse_update(_update(text="/new")) == []
    assert telegram.parse_update(_update(text="/compact")) == []
    assert telegram.parse_update(_update(text="/start")) == []


def test_a_slash_inside_a_sentence_is_still_a_message():
    found = telegram.parse_update(_update(text="键盘上 / 这个键坏了"))
    assert len(found) == 1
    assert found[0].text == "键盘上 / 这个键坏了"


def test_updates_without_a_message_are_ignored():
    assert telegram.parse_update({"update_id": 2, "edited_message": {"text": "x"}}) == []
    assert telegram.parse_update({}) == []


def test_secret_header_is_checked():
    assert telegram.verify_secret("S", "S")
    assert not telegram.verify_secret("other", "S")
    assert not telegram.verify_secret(None, "S")
    assert not telegram.verify_secret("S", None)
    assert not telegram.verify_secret("S", "")


def test_send_raises_on_api_error(monkeypatch):
    monkeypatch.setattr(telegram, "_settings", lambda: _fake_settings())
    monkeypatch.setattr(
        telegram.httpx, "post", lambda *a, **k: httpx.Response(403, text="forbidden")
    )
    with pytest.raises(RuntimeError):
        telegram.send_text("42", "hi")


def test_send_posts_to_send_message(monkeypatch):
    monkeypatch.setattr(telegram, "_settings", lambda: _fake_settings())
    captured = {}

    def fake_post(url, json=None, timeout=None):
        captured.update(url=url, json=json)
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(telegram.httpx, "post", fake_post)
    telegram.send_text("42", "hi")
    assert captured["url"].endswith("/botT/sendMessage")
    assert captured["json"] == {"chat_id": "42", "text": "hi"}


def test_group_message_carries_the_chat_not_just_the_speaker():
    payload = {
        "update_id": 9,
        "message": {
            "message_id": 30,
            "date": 1700000000,
            "from": {"id": 42, "first_name": "小明"},
            "chat": {"id": -1001234, "type": "supergroup", "title": "家庭群"},
            "text": "晚上吃什么",
        },
    }
    found = telegram.parse_update(payload)
    assert len(found) == 1
    message = found[0]
    assert message.sender_id == "42"
    assert message.chat_id == "-1001234"
    assert message.chat_title == "家庭群"


def test_private_message_has_no_separate_chat():
    payload = {
        "update_id": 10,
        "message": {
            "message_id": 31,
            "date": 1700000000,
            "from": {"id": 42, "first_name": "小明"},
            "chat": {"id": 42, "type": "private"},
            "text": "在吗",
        },
    }
    found = telegram.parse_update(payload)
    assert found[0].chat_id is None and found[0].chat_title is None
