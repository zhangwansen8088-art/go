"""Automatic replying: the one feature that sends as the user.

Everything here is about the guards, because the failure mode is a message a
real person receives in the user's name and cannot be unsent. So:

* level 0 does nothing, level 1 only drafts, level 2+ may send;
* a group chat never auto-sends — a reply meant for one person going to a
  room is the worst version of this feature;
* quiet hours, an hourly cap, and an unresolved memory conflict each turn a
  would-be automatic send into a draft. None of them fail the task: the
  candidates are still there for the user to press send on;
* a send that errors is recorded as failed and never retried, because a retry
  would be a second message to the same person.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

TZ = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def base_settings(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "auto_reply_enabled", True, raising=False)
    monkeypatch.setattr(settings, "auto_reply_hourly_cap", 5, raising=False)
    monkeypatch.setattr(settings, "auto_reply_quiet_start", 22, raising=False)
    monkeypatch.setattr(settings, "auto_reply_quiet_end", 8, raising=False)
    monkeypatch.setattr(settings, "digest_timezone", "Asia/Shanghai", raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "token", raising=False)
    return settings


@pytest.fixture
def daytime(monkeypatch):
    """Pin the clock to an hour outside the quiet window.

    Without this the suite's result depends on when it runs: at 07:30 local
    every would-be send falls into the 22–8 quiet window and becomes a draft.
    """
    from app.super_agent.workflows import auto_reply

    monkeypatch.setattr(
        auto_reply, "_now", lambda: datetime(2026, 11, 26, 14, 0, tzinfo=TZ)
    )


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"auto-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _contact(user_id: int, name: str, level: int) -> int:
    from app.db import SessionLocal
    from app.models.contact import Contact

    with SessionLocal() as session:
        contact = Contact(
            user_id=user_id,
            display_name=name,
            relation="friend",
            auto_reply_level=level,
        )
        session.add(contact)
        session.commit()
        return contact.id


def _event(user_id: int, contact_id: int | None, *, chat_id: str | None = None) -> int:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="telegram", label="自动回复测试")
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


def _stub_model(monkeypatch, text: str = "明天下午两点以后都可以。"):
    from app.super_agent.workflows import auto_reply

    class _Result:
        content = f'["{text}"]'
        provider = "test"
        model = "test"
        input_tokens = 0
        output_tokens = 0

    monkeypatch.setattr(
        auto_reply.model_gateway, "generate", lambda system, user, **kw: _Result()
    )


def _capture_sends(monkeypatch) -> list[tuple[str, str]]:
    from app.super_agent.workflows import auto_reply

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        auto_reply,
        "_send",
        lambda platform, to, text, image=None, account=None: sent.append((to, text)),
    )
    return sent


def _run(task_id: int):
    from app.db import SessionLocal
    from app.models.task import Task
    from app.super_agent.workflows import auto_reply

    with SessionLocal() as session:
        result = auto_reply.run(session, session.get(Task, task_id))
        session.commit()
    return result


def _outbound() -> list:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        return session.query(OutboundMessage).order_by(OutboundMessage.id).all()


def test_level_two_sends_one_message_and_records_it(base_settings, daytime, monkeypatch):
    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    result = _run(_task(user_id, event_id))

    assert len(sent) == 1
    assert sent[0][1] == "明天下午两点以后都可以。"
    assert result.sent is True
    rows = _outbound()
    assert len(rows) == 1
    assert rows[0].status == "sent"
    assert rows[0].event_id == event_id


def test_level_one_only_drafts(base_settings, monkeypatch):
    user_id = _user()
    contact = _contact(user_id, "小王", 1)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert result.sent is False
    with SessionLocal() as session:
        assert session.query(ReplyCandidate).count() == 1


def test_level_zero_does_nothing(base_settings, monkeypatch):
    user_id = _user()
    contact = _contact(user_id, "小王", 0)
    event_id = _event(user_id, contact)
    called = []
    from app.super_agent.workflows import auto_reply

    monkeypatch.setattr(
        auto_reply.model_gateway, "generate", lambda s, u, **kw: called.append(1)
    )
    sent = _capture_sends(monkeypatch)

    result = _run(_task(user_id, event_id))

    assert called == []
    assert sent == []
    assert result.sent is False


def test_the_global_switch_off_beats_a_level_two_contact(base_settings, monkeypatch):
    base_settings.auto_reply_enabled = False
    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert result.sent is False


def test_a_group_chat_is_never_answered_automatically(base_settings, monkeypatch):
    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact, chat_id="-100123")
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert "group" in (result.reason or "")


def test_quiet_hours_turn_the_send_into_a_draft(base_settings, monkeypatch):
    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    from app.super_agent.workflows import auto_reply

    monkeypatch.setattr(
        auto_reply, "_now", lambda: datetime(2026, 11, 26, 23, 30, tzinfo=TZ)
    )

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert "quiet" in (result.reason or "")
    # The draft is still there for the user to send by hand.
    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    with SessionLocal() as session:
        assert session.query(ReplyCandidate).count() == 1


def test_the_hourly_cap_turns_the_send_into_a_draft(base_settings, daytime, monkeypatch):
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    # Relative to the pinned clock, not the real one: the workflow compares
    # against its own "now", and a real-time row would fall outside the hour.
    now = datetime(2026, 11, 26, 14, 0, tzinfo=TZ)
    with SessionLocal() as session:
        for index in range(5):
            session.add(
                OutboundMessage(
                    user_id=user_id,
                    contact_id=contact,
                    platform="telegram",
                    to_handle="15551234567",
                    content=f"之前发过的第 {index} 条",
                    status="sent",
                    created_at=now - timedelta(minutes=5),
                )
            )
        session.commit()

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert "cap" in (result.reason or "")


def test_an_unresolved_memory_conflict_blocks_the_send(base_settings, daytime, monkeypatch):
    from app.db import SessionLocal
    from app.models.memory import Memory
    from app.models.memory_proposal import MemoryProposal

    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    with SessionLocal() as session:
        memory = Memory(
            user_id=user_id,
            contact_id=contact,
            content="小王住在城东",
            source_event_ids=[],
            approved_at=datetime.now(timezone.utc),
        )
        session.add(memory)
        session.flush()
        session.add(
            MemoryProposal(
                user_id=user_id,
                contact_id=contact,
                conflict_memory_id=memory.id,
                content="小王住在城西",
                source_event_ids=[],
                status="pending",
            )
        )
        session.commit()

    result = _run(_task(user_id, event_id))

    assert sent == []
    assert "conflict" in (result.reason or "")


def test_a_failed_send_is_recorded_and_not_retried(base_settings, daytime, monkeypatch):
    from app.super_agent.workflows import auto_reply

    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)

    calls = []

    def boom(platform, to, text, image=None, account=None):
        calls.append(1)
        raise RuntimeError("telegram sendMessage returned 400")

    monkeypatch.setattr(auto_reply, "_send", boom)

    result = _run(_task(user_id, event_id))

    # One attempt only: a retry would be a second message to the same person.
    assert len(calls) == 1
    assert result.sent is False
    rows = _outbound()
    assert len(rows) == 1
    assert rows[0].status == "failed"
    # The reason is stored, but not the message text twice.
    assert "400" in (rows[0].error or "")


def test_queue_skips_a_level_zero_contact(base_settings):
    from app import auto_reply as queue
    from app.db import SessionLocal
    from app.models.task import Task

    user_id = _user()
    contact = _contact(user_id, "小王", 0)
    event_id = _event(user_id, contact)

    with SessionLocal() as session:
        from app.models.event import Event

        task = queue.queue_if_eligible(session, session.get(Event, event_id))
        session.commit()

    assert task is None
    with SessionLocal() as session:
        assert session.query(Task).filter(Task.task_type == "auto_reply").count() == 0


def test_queue_creates_one_task_per_event(base_settings):
    from app import auto_reply as queue
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.task import Task

    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)

    with SessionLocal() as session:
        event = session.get(Event, event_id)
        first = queue.queue_if_eligible(session, event)
        second = queue.queue_if_eligible(session, event)
        session.commit()
        first_id = first.id if first else None

    assert first_id is not None
    assert second is not None and second.id == first_id
    with SessionLocal() as session:
        assert session.query(Task).filter(Task.task_type == "auto_reply").count() == 1


def test_a_failed_image_choice_still_sends_the_text(base_settings, daytime, monkeypatch):
    """An image is an extra. A chooser that blows up must not lose the reply —
    the whole message going unsent because a picture search failed is a far
    worse outcome than an image-less reply."""
    from app import image_library

    user_id = _user()
    contact = _contact(user_id, "小王", 2)
    event_id = _event(user_id, contact)
    _stub_model(monkeypatch)
    sent = _capture_sends(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("chooser exploded")

    monkeypatch.setattr(image_library, "choose_for_reply", boom)

    result = _run(_task(user_id, event_id))

    assert result.sent is True
    assert len(sent) == 1
