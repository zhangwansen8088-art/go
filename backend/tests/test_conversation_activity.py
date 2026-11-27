"""The conversation list has to see our own replies.

The list is built from ``events`` — what arrived. What we sent lives in
``outbound_messages``, and the list knew nothing about it, so two things went
wrong at once:

* a conversation whose only recent activity is a reply we sent sorts as if
  nothing happened, and
* the thread view refreshes when the list says something moved. Counting only
  arrivals meant a message we sent never moved anything, so it did not appear
  until the page was reloaded by hand.

``last_at`` is therefore the later of the two sides, and ``count`` stays the
count of arrivals (it is labelled "N 条" and means messages received; changing
its meaning would misreport every existing row).
"""

import uuid
from datetime import datetime, timedelta, timezone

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


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"cv-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _source(user_id: int) -> int:
    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        src = DataSource(user_id=user_id, kind="telegram", label="TG")
        session.add(src)
        session.commit()
        return src.id


def _event(user_id: int, source_id: int, sender: str, minutes_ago: int) -> None:
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        session.add(
            Event(
                user_id=user_id,
                source_id=source_id,
                sender=sender,
                content=f"收到的第 {minutes_ago} 分钟",
                external_id=f"e-{uuid.uuid4().hex}",
                happened_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
                status="ready",
            )
        )
        session.commit()


def _outbound(user_id: int, handle: str, minutes_ago: int) -> None:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        session.add(
            OutboundMessage(
                user_id=user_id,
                platform="telegram",
                to_handle=handle,
                content="我发出去的",
                status="sent",
                created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
            )
        )
        session.commit()


def _rows(client, user_id: int) -> list[dict]:
    return client.get("/api/conversations", params={"user_id": user_id}).json()


def test_a_reply_we_sent_is_the_conversation_s_latest_activity(client):
    """Their message is older than our reply; the list must say our reply is
    the newest thing in that conversation."""
    user_id = _user()
    source_id = _source(user_id)
    _event(user_id, source_id, "555", minutes_ago=60)
    _outbound(user_id, "555", minutes_ago=1)

    row = next(r for r in _rows(client, user_id) if r["key"] == "555")

    their_at = datetime.now(timezone.utc) - timedelta(minutes=60)
    assert datetime.fromisoformat(row["last_at"].replace("Z", "+00:00")) > their_at


def test_the_received_count_is_not_changed_by_our_replies(client):
    user_id = _user()
    source_id = _source(user_id)
    _event(user_id, source_id, "555", minutes_ago=60)
    _event(user_id, source_id, "555", minutes_ago=50)
    _outbound(user_id, "555", minutes_ago=1)

    row = next(r for r in _rows(client, user_id) if r["key"] == "555")

    assert row["count"] == 2, "count 仍然是收到的条数"


def test_an_outbound_only_conversation_is_listed(client):
    """A reply to someone who has not written yet still belongs in the list:
    otherwise the console loses a thread the moment we start it."""
    user_id = _user()
    _outbound(user_id, "777", minutes_ago=2)

    rows = _rows(client, user_id)

    hit = next((r for r in rows if r["key"] == "777"), None)
    assert hit is not None, "只发过消息的会话也应该出现在列表里"
    assert hit["count"] == 0
