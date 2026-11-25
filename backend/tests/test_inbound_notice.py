"""Instant notices for inbound gateway messages, with quiet hours."""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def notify_on(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "notify_enabled", True, raising=False)
    monkeypatch.setattr(settings, "notify_chat_id", "999", raising=False)
    monkeypatch.setattr(settings, "notify_timezone", "Asia/Shanghai", raising=False)
    # Quiet hours off by default here: these tests are about what the notice
    # says, and a wall-clock-dependent window would make them pass or fail by
    # the hour the suite happens to run. The quiet path is its own test below.
    monkeypatch.setattr(settings, "notify_quiet_start", 0, raising=False)
    monkeypatch.setattr(settings, "notify_quiet_end", 0, raising=False)
    return settings


def _event(platform: str = "whatsapp", content: str = "今晚一起吃饭吗") -> tuple[int, int]:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"notice-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind=platform, label="提醒测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="15551234567",
            content=content,
            external_id=f"ext-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
        )
        session.add(event)
        session.commit()
        return event.id, user.id


def _task(session, event_id: int):
    from app.models.task import Task

    task = Task(
        task_type="inbound_notice",
        idempotency_key=f"notice-test-{uuid.uuid4().hex}",
        payload={"event_id": event_id, "platform": "whatsapp"},
    )
    session.add(task)
    session.flush()
    return task


def test_notice_names_the_platform_sender_and_content(notify_on, monkeypatch):
    from app.super_agent.workflows import inbound_notice

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        inbound_notice, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    event_id, _ = _event()

    from app.db import SessionLocal

    with SessionLocal() as session:
        result = inbound_notice.run(session, _task(session, event_id))

    assert result.sent is True
    chat_id, text = sent[0]
    assert chat_id == "999"
    assert "WhatsApp" in text
    assert "15551234567" in text
    assert "今晚一起吃饭吗" in text


def test_quiet_hours_suppress_the_notice(notify_on, monkeypatch):
    from app.super_agent.workflows import inbound_notice

    # 0-24 means "quiet all day", which makes the check deterministic.
    monkeypatch.setattr(notify_on, "notify_quiet_start", 0)
    monkeypatch.setattr(notify_on, "notify_quiet_end", 24)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        inbound_notice, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    event_id, _ = _event()

    from app.db import SessionLocal

    with SessionLocal() as session:
        result = inbound_notice.run(session, _task(session, event_id))

    assert result.sent is False
    assert sent == []


def test_disabled_means_no_notice(monkeypatch):
    from app.config import settings
    from app.super_agent.workflows import inbound_notice

    monkeypatch.setattr(settings, "notify_enabled", False, raising=False)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        inbound_notice, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    event_id, _ = _event()

    from app.db import SessionLocal

    with SessionLocal() as session:
        result = inbound_notice.run(session, _task(session, event_id))

    assert result.sent is False
    assert sent == []


def test_queueing_is_idempotent_and_off_when_disabled(notify_on, monkeypatch):
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models.task import Task
    from app.notify import queue_notice

    event_id, _ = _event()
    from app.models.event import Event

    with SessionLocal() as session:
        event = session.get(Event, event_id)
        queue_notice(session, event, "whatsapp")
        queue_notice(session, event, "whatsapp")
        session.commit()
        count = session.execute(
            select(func.count())
            .select_from(Task)
            .where(Task.idempotency_key == f"inbound-notice:{event_id}")
        ).scalar_one()
    assert count == 1

    monkeypatch.setattr(notify_on, "notify_enabled", False)
    event2_id, _ = _event()
    with SessionLocal() as session:
        event = session.get(Event, event2_id)
        queue_notice(session, event, "whatsapp")
        session.commit()
        count = session.execute(
            select(func.count())
            .select_from(Task)
            .where(Task.idempotency_key == f"inbound-notice:{event2_id}")
        ).scalar_one()
    assert count == 0


def test_notice_skips_a_non_configured_account(notify_on, monkeypatch):
    from app.super_agent.workflows import inbound_notice

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        inbound_notice, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    event_id, other_user = _event()
    monkeypatch.setattr(notify_on, "notify_user_id", other_user + 1000)

    from app.db import SessionLocal

    with SessionLocal() as session:
        result = inbound_notice.run(session, _task(session, event_id))

    assert result.sent is False
    assert sent == []


def test_notice_prefers_the_sender_name_over_the_id(notify_on, monkeypatch):
    from app.super_agent.workflows import inbound_notice

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        inbound_notice, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    event_id, _ = _event()
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.task import Task

    with SessionLocal() as session:
        event = session.get(Event, event_id)
        event.sender_name = "张三"
        session.commit()
        task = Task(
            task_type="inbound_notice",
            idempotency_key="k-name",
            payload={"event_id": event_id, "platform": "whatsapp"},
        )
        session.add(task)
        session.flush()
        result = inbound_notice.run(session, task)

    assert result.sent is True
    assert "张三" in sent[0][1]
