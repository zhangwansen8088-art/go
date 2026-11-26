"""Group chats are stored but not analysed by default.

A group is a room. Every message in it costs an analysis call, and the result
is a summary of a conversation the user may not have been part of — while the
memory scoping this system built is per person, and a room has no one person to
attribute a fact to. Analysing groups by default therefore spends money to
produce facts that cannot be filed.

The switch is ``INGEST_GROUP_MESSAGES`` (default off):

* **off** — a group message is stored (it is still something that happened, and
  the operator can read it) but is not queued for analysis, does not produce an
  analysis, and never reaches memory extraction or auto-reply.
* **on** — the old behaviour, for an operator who wants a specific busy room
  followed.

Storing without analysing is the point: "we did not look at this" is different
from "this never arrived", and only the first is true.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as t:
        yield t


def _settings(monkeypatch, *, groups: bool):
    from app.config import settings

    monkeypatch.setattr(settings, "ingest_group_messages", groups, raising=False)
    # Telegram must look configured or the webhook answers 404.
    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", None, raising=False)
    monkeypatch.setattr(settings, "telegram_source_id", None, raising=False)
    return settings


def _seed_source(user_id: int) -> int:
    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        src = DataSource(user_id=user_id, kind="telegram", label="TG")
        session.add(src)
        session.commit()
        return src.id


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        u = User(email=f"grp-{uuid.uuid4().hex}@example.com")
        session.add(u)
        session.commit()
        return u.id


def _deliver(client, *, chat_id: int | None, text: str, update_id: int):
    """Post one Telegram update, group or private."""
    message = {
        "message_id": update_id,
        "from": {"id": 111, "first_name": "阿明"},
        "chat": {"id": chat_id if chat_id is not None else 111, "type": "group" if chat_id else "private"},
        "date": 1_790_000_000,
        "text": text,
    }
    if chat_id is not None:
        message["chat"]["title"] = "家人群"
    import json

    body = json.dumps({"update_id": update_id, "message": message}).encode()
    return client.post(
        "/api/gateways/telegram/webhook",
        content=body,
        headers={"X-Telegram-Bot-Api-Secret-Token": "s"},
    )


def test_a_group_message_is_stored_but_not_analysed(client, monkeypatch):
    settings = _settings(monkeypatch, groups=False)
    user_id = _user()
    source_id = _seed_source(user_id)
    settings.telegram_user_id = user_id  # type: ignore[misc]
    settings.telegram_source_id = source_id  # type: ignore[misc]

    response = _deliver(client, chat_id=-1001, text="群里的一条消息", update_id=1)

    assert response.status_code == 200
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.task import Task

    with SessionLocal() as session:
        events = session.query(Event).all()
        tasks = session.query(Task).filter(Task.task_type == "event_analysis").all()

    # Stored: it did happen.
    assert len(events) == 1
    assert events[0].chat_id == "-1001"
    # Not analysed: no task was queued.
    assert tasks == []


def test_a_private_message_is_still_analysed(client, monkeypatch):
    """The default must not disable the ordinary path."""
    settings = _settings(monkeypatch, groups=False)
    user_id = _user()
    source_id = _seed_source(user_id)
    settings.telegram_user_id = user_id  # type: ignore[misc]
    settings.telegram_source_id = source_id  # type: ignore[misc]

    response = _deliver(client, chat_id=None, text="私聊消息", update_id=2)

    assert response.status_code == 200
    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        tasks = session.query(Task).filter(Task.task_type == "event_analysis").all()
    assert len(tasks) == 1


def test_the_switch_turns_group_analysis_back_on(client, monkeypatch):
    settings = _settings(monkeypatch, groups=True)
    user_id = _user()
    source_id = _seed_source(user_id)
    settings.telegram_user_id = user_id  # type: ignore[misc]
    settings.telegram_source_id = source_id  # type: ignore[misc]

    _deliver(client, chat_id=-1002, text="群消息", update_id=3)

    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        tasks = session.query(Task).filter(Task.task_type == "event_analysis").all()
    assert len(tasks) == 1