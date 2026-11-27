"""Where a reply is filed, when it was said in a room.

A group reply is addressed to the member who spoke, but the conversation it
belongs to is the group. Recording the member as the handle put the row in a
private thread that does not exist, so a group reply was written and then
never shown anywhere — the same "written but invisible" failure as the
hand-send path, reached through a different door.

Driven through ``auto_reply.run`` like the other tests in this area, not by
calling an internal helper: the helper does what it is told, and only the
caller knows whether it was told the right thing.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def day_clock(monkeypatch):
    """Auto-reply stays quiet overnight; pin the clock so the result does not
    depend on when the suite runs.

    14:00 is Shanghai wall-clock, so the UTC instant is 06:00 — a
    UTC-hour fixture would land at 22:00 local and be held as a draft.
    """
    from app.super_agent.workflows import auto_reply as mod

    fixed = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(mod, "_now", lambda: fixed)
    return fixed


@pytest.fixture
def settings_ok(monkeypatch):
    from app.config import settings

    # Everything the auto-reply gate reads. Miss one and the workflow returns
    # quietly with no row, which looks exactly like the bug this file pins.
    monkeypatch.setattr(settings, "auto_reply_enabled", True, raising=False)
    monkeypatch.setattr(settings, "auto_reply_hourly_cap", 100, raising=False)
    monkeypatch.setattr(settings, "auto_reply_quiet_start", 22, raising=False)
    monkeypatch.setattr(settings, "auto_reply_quiet_end", 8, raising=False)
    monkeypatch.setattr(settings, "digest_timezone", "Asia/Shanghai", raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "token", raising=False)
    # Groups are not answered automatically by default; this test is about
    # what such a reply is filed under, so the guard is opened for it.
    monkeypatch.setattr(settings, "ingest_group_messages", True, raising=False)
    return settings


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"gk-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _contact(user_id: int) -> int:
    from app.db import SessionLocal
    from app.models.contact import Contact

    with SessionLocal() as session:
        contact = Contact(
            user_id=user_id,
            display_name="阿明",
            relation="friend",
            auto_reply_level=2,
        )
        session.add(contact)
        session.commit()
        return contact.id


def _event(user_id: int, contact_id: int, *, chat_id: str | None) -> int:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="telegram", label="群聊")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user_id,
            source_id=source.id,
            sender="15551234567",
            chat_id=chat_id,
            content="明天有空吗？",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            contact_id=contact_id,
            status="ready",
        )
        session.add(event)
        session.commit()
        return event.id


def _task(user_id: int, event_id: int) -> int:
    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(
            task_type="auto_reply",
            idempotency_key=f"auto-reply:{event_id}",
            payload={"user_id": user_id, "event_id": event_id},
        )
        session.add(task)
        session.commit()
        return task.id


def _run(task_id: int):
    from app.db import SessionLocal
    from app.models.task import Task
    from app.super_agent.workflows import auto_reply

    with SessionLocal() as session:
        result = auto_reply.run(session, session.get(Task, task_id))
        session.commit()
    return result


def _stub(monkeypatch):
    from app.super_agent.workflows import auto_reply

    class _Result:
        content = '["明天下午两点以后都可以。"]'
        provider = "test"
        model = "test"
        input_tokens = 0
        output_tokens = 0

    monkeypatch.setattr(
        auto_reply.model_gateway, "generate", lambda system, user, **kw: _Result()
    )
    monkeypatch.setattr(
        auto_reply, "_send", lambda platform, to, text, image=None: {"ok": True}
    )


def _outbound() -> list:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).order_by(OutboundMessage.id).all()


def test_a_group_message_is_never_answered_automatically(
    settings_ok, day_clock, monkeypatch
):
    """The reason the outbound key can be ``chat_id or sender``: a group is
    never reached on this path at all. This pins the guard that keeps that
    true, so a later change that starts answering rooms has to come here and
    see why it exists."""
    user_id = _user()
    contact_id = _contact(user_id)
    event_id = _event(user_id, contact_id, chat_id="-5005")
    _stub(monkeypatch)

    result = _run(_task(user_id, event_id))

    assert result.sent is False
    assert "group" in (result.reason or "").lower()
    assert _outbound() == [], "a room must produce no outbound row"


def test_a_private_reply_is_still_filed_under_the_sender(
    settings_ok, day_clock, monkeypatch
):
    """The group fix must not move a private reply: a private conversation's
    key is the sender."""
    user_id = _user()
    contact_id = _contact(user_id)
    event_id = _event(user_id, contact_id, chat_id=None)
    _stub(monkeypatch)

    _run(_task(user_id, event_id))

    rows = _outbound()
    assert len(rows) == 1
    assert rows[0].to_handle == "15551234567"
