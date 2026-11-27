"""What we sent, read back per conversation.

The thread view shows both sides, which means it needs the messages we sent
out — and those do not live in ``events``. They live in ``outbound_messages``,
written whenever a reply goes out by hand or automatically. Until this
endpoint existed the console could only see the other person's half of the
conversation, so a sent reply simply vanished from the page that produced it.

Two rules the endpoint has to hold:

* **Scoped to one conversation.** ``to_handle`` is what we sent to; the
  conversation key is that same identity, so one thread never shows another's
  replies.
* **One person's messages only.** ``user_id`` is checked against the session,
  like every other list endpoint.

A failed send is included, because "we tried and it failed" is part of the
conversation — dropping it would make the failure invisible in the one place
the operator is looking.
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


def _seed(handle: str = "15551234567") -> tuple[int, int]:
    """A user and its id; the caller sends messages to ``handle``."""
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"out-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id, user.id


def _send(
    user_id: int,
    handle: str,
    content: str,
    *,
    minutes_ago: int = 0,
    status: str = "sent",
    contact_id: int | None = None,
    event_id: int | None = None,
) -> int:
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    with SessionLocal() as session:
        row = OutboundMessage(
            user_id=user_id,
            contact_id=contact_id,
            event_id=event_id,
            platform="telegram",
            to_handle=handle,
            content=content,
            status=status,
            created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        )
        session.add(row)
        session.commit()
        return row.id


def test_it_returns_what_we_sent_to_that_conversation(client):
    user_id, _ = _seed()
    _send(user_id, "15551234567", "明天下午可以。", minutes_ago=10)
    _send(user_id, "15551234567", "那就三点见。", minutes_ago=5)

    response = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    )

    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 2
    # Oldest first: the thread merges by time, and this endpoint's order is
    # the order the reader expects for one side.
    assert [r["content"] for r in rows] == ["明天下午可以。", "那就三点见。"]
    assert all(r["direction"] == "out" for r in rows)


def test_another_conversation_s_messages_do_not_leak_in(client):
    user_id, _ = _seed()
    _send(user_id, "15551234567", "给这个人的")
    _send(user_id, "15559999999", "给另一个人的")

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert [r["content"] for r in rows] == ["给这个人的"]


def test_another_user_s_messages_do_not_leak_in(client):
    user_id, _ = _seed()
    other_id, _ = _seed()
    _send(user_id, "15551234567", "我的")
    _send(other_id, "15551234567", "别人的")

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert [r["content"] for r in rows] == ["我的"]


def test_a_failed_send_still_shows(client):
    """The operator needs to see that a message did not go out — hiding it
    would make the failure look like it never happened."""
    user_id, _ = _seed()
    _send(user_id, "15551234567", "这条没发出去", status="failed")

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert len(rows) == 1
    assert rows[0]["status"] == "failed"


def test_a_group_conversation_reads_by_group_id(client):
    """A group thread is keyed by the group id, and ``to_handle`` holds
    whatever we sent to. Reading the same group back must find it."""
    user_id, _ = _seed()
    _send(user_id, "-5005", "群里说的")

    rows = client.get(
        "/api/conversations/-5005/outbound", params={"user_id": user_id}
    ).json()

    assert [r["content"] for r in rows] == ["群里说的"]


def test_the_limit_is_honoured(client):
    user_id, _ = _seed()
    for i in range(5):
        _send(user_id, "15551234567", f"第 {i} 条", minutes_ago=10 - i)

    rows = client.get(
        "/api/conversations/15551234567/outbound",
        params={"user_id": user_id, "limit": 2},
    ).json()

    assert len(rows) == 2
    # The limit takes the latest, not the oldest.
    assert [r["content"] for r in rows] == ["第 3 条", "第 4 条"]


def test_a_send_with_no_handle_match_is_not_returned(client):
    """A reply that went out through a source whose ``to_handle`` differs from
    the conversation key (a group replied to by member id, say) must not be
    attributed to the group thread it never belonged to."""
    user_id, _ = _seed()
    _send(user_id, "someone-else", "不该出现在这里")

    rows = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    ).json()

    assert rows == []


def test_an_empty_conversation_returns_an_empty_list(client):
    user_id, _ = _seed()

    response = client.get(
        "/api/conversations/15551234567/outbound", params={"user_id": user_id}
    )

    assert response.status_code == 200
    assert response.json() == []
