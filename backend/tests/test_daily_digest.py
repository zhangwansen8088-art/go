"""The daily digest: enqueued once per local day, sent once messages exist."""

import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

TZ = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def settings_on(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "digest_enabled", True, raising=False)
    monkeypatch.setattr(settings, "digest_hour", 21, raising=False)
    monkeypatch.setattr(settings, "digest_timezone", "Asia/Shanghai", raising=False)
    monkeypatch.setattr(settings, "digest_chat_id", "999", raising=False)
    return settings


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"digest-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _events(user_id: int, contents: list[tuple[str, str]]) -> None:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="import", label="摘要测试")
        session.add(source)
        session.flush()
        now = datetime.now(timezone.utc)
        for sender, content in contents:
            session.add(
                Event(
                    user_id=user_id,
                    source_id=source.id,
                    sender=sender,
                    content=content,
                    external_id=f"ext-{uuid.uuid4().hex}",
                    happened_at=now,
                )
            )
        session.commit()


def _task_count() -> int:
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        return session.execute(
            select(func.count()).select_from(Task).where(Task.task_type == "daily_digest")
        ).scalar_one()


def test_enqueues_once_per_day_and_only_after_the_configured_hour(database_url, settings_on):
    from app.db import SessionLocal
    from app.digest import enqueue_due

    _user()
    morning = datetime(2026, 11, 25, 9, 0, tzinfo=TZ)
    evening = datetime(2026, 11, 25, 21, 30, tzinfo=TZ)

    with SessionLocal() as session:
        created = enqueue_due(session, morning)
        session.commit()
    assert created == 0
    assert _task_count() == 0

    with SessionLocal() as session:
        created = enqueue_due(session, evening)
        session.commit()
    assert created >= 1
    first = _task_count()
    assert first >= 1

    # A second tick the same evening must not add another round of tasks.
    with SessionLocal() as session:
        enqueue_due(session, evening + timedelta(hours=1))
        session.commit()
    assert _task_count() == first


def test_digest_sends_a_summary_of_todays_messages(database_url, settings_on, monkeypatch):
    from app.super_agent.workflows import daily_digest

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        daily_digest, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    user_id = _user()
    _events(user_id, [("甲", "今天去爬山了"), ("乙", "晚上吃火锅吧")])

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(task_type="daily_digest", idempotency_key="k", payload={"user_id": user_id})
        session.add(task)
        session.commit()
        result = daily_digest.run(session, task)

    assert result.sent is True
    assert len(sent) == 1
    chat_id, text = sent[0]
    assert chat_id == "999"
    assert "2 条" in text
    assert "甲" in text and "乙" in text


def test_digest_sends_nothing_on_an_empty_day(database_url, settings_on, monkeypatch):
    from app.super_agent.workflows import daily_digest

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        daily_digest, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    user_id = _user()

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(task_type="daily_digest", idempotency_key="k2", payload={"user_id": user_id})
        session.add(task)
        session.commit()
        result = daily_digest.run(session, task)

    assert result.sent is False
    assert sent == []


def test_only_the_configured_account_gets_a_digest(database_url, settings_on, monkeypatch):
    from app.db import SessionLocal
    from app.digest import enqueue_due

    main = _user()
    other = _user()
    monkeypatch.setattr(settings_on, 'digest_user_id', main)
    day = datetime(2026, 11, 26, 21, 30, tzinfo=TZ)

    from sqlalchemy import select
    from app.models.task import Task

    with SessionLocal() as session:
        enqueue_due(session, day)
        session.commit()
        payloads = [
            row.payload.get("user_id")
            for row in session.execute(
                select(Task).where(Task.task_type == "daily_digest")
            ).scalars()
        ]

    assert main in payloads
    assert other not in payloads


def test_a_digest_queued_for_one_day_still_covers_it_after_midnight(
    database_url, settings_on, monkeypatch
):
    """A retry that lands after local midnight must still summarise its day.

    The task is enqueued at 21:00 for 2026-11-25; if it is only processed at
    00:30 the next morning, "today" is no longer the day it was created for.
    """
    from app.super_agent.workflows import daily_digest

    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        daily_digest, "_send", lambda chat_id, text: sent.append((chat_id, text))
    )
    user_id = _user()

    # One message on the evening of the 25th (Asia/Shanghai).
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.task import Task

    evening = datetime(2026, 11, 25, 20, 0, tzinfo=TZ)
    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="import", label="跨夜测试")
        session.add(source)
        session.flush()
        session.add(
            Event(
                user_id=user_id,
                source_id=source.id,
                sender="甲",
                content="25 号晚上的消息",
                external_id="cross-midnight",
                happened_at=evening,
            )
        )
        session.commit()

        # The task carries the day it was queued for.
        task = Task(
            task_type="daily_digest",
            idempotency_key="k-midnight",
            payload={"user_id": user_id, "day": "2026-11-25"},
        )
        session.add(task)
        session.flush()

        # Processed at 00:30 on the 26th.
        later = datetime(2026, 11, 26, 0, 30, tzinfo=TZ)
        monkeypatch.setattr(
            daily_digest, "_now", lambda: later, raising=False
        )
        result = daily_digest.run(session, task)

    assert result.sent is True
    assert "25 号晚上的消息" in sent[0][1]
    assert "11-25" in sent[0][1]


def test_enqueue_stamps_the_local_day_onto_the_task(database_url, settings_on):
    from datetime import datetime as dt

    from sqlalchemy import select

    from app.db import SessionLocal
    from app.digest import enqueue_due
    from app.models.task import Task

    _user()
    evening = dt(2026, 11, 27, 21, 30, tzinfo=TZ)
    with SessionLocal() as session:
        enqueue_due(session, evening)
        session.commit()
        payloads = [
            row.payload
            for row in session.execute(
                select(Task).where(Task.task_type == "daily_digest")
            ).scalars()
        ]

    assert payloads and all(p.get("day") == "2026-11-27" for p in payloads)
