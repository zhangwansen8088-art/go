"""Hand-sending a draft, and the guards that also cover it.

The automatic path is tested in test_auto_reply.py. What matters here is that
pressing send in the console goes through the same ``outbound_messages`` table:
the hourly cap covers hand-sent replies too, the audit trail is complete, and a
failed send is recorded rather than vanishing.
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

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed() -> tuple[int, int, int]:
    """A user, an event from a Telegram sender, and one candidate."""
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.reply_candidate import ReplyCandidate
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"send-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="发送测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="15551234567",
            content="明天有空吗？",
            external_id=f"e-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            status="ready",
        )
        session.add(event)
        session.flush()
        candidate = ReplyCandidate(
            event_id=event.id,
            request_id=f"req-{uuid.uuid4().hex}",
            content="明天下午可以。",
            provider="test",
            model="test",
            input_tokens=0,
            output_tokens=0,
            used_memory_ids=[],
        )
        session.add(candidate)
        session.commit()
        return user.id, event.id, candidate.id


def test_sending_records_an_outbound_row(client, monkeypatch):
    from app.api import replies
    from app.models.outbound_message import OutboundMessage
    from app.db import SessionLocal

    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        replies.auto_reply_workflow,
        "_send",
        lambda platform, to, text, account=None: sent.append((platform, to, text)),
    )

    user_id, event_id, candidate_id = _seed()
    response = client.post(
        f"/api/events/{event_id}/replies/send",
        json={"user_id": user_id, "candidate_id": candidate_id},
    )

    assert response.status_code == 200
    assert sent == [("telegram", "15551234567", "明天下午可以。")]
    with SessionLocal() as session:
        row = session.query(OutboundMessage).one()
    assert row.status == "sent"
    assert row.candidate_id == candidate_id
    assert row.content == "明天下午可以。"


def test_an_edited_text_is_what_goes_out(client, monkeypatch):
    from app.api import replies
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    sent: list[str] = []
    monkeypatch.setattr(
        replies.auto_reply_workflow,
        "_send",
        lambda platform, to, text, account=None: sent.append(text),
    )

    user_id, event_id, candidate_id = _seed()
    client.post(
        f"/api/events/{event_id}/replies/send",
        json={
            "user_id": user_id,
            "candidate_id": candidate_id,
            "content": "明天下午两点，可以吗？",
        },
    )

    assert sent == ["明天下午两点，可以吗？"]
    with SessionLocal() as session:
        assert session.query(OutboundMessage).one().content == "明天下午两点，可以吗？"


def test_a_failed_send_is_recorded_and_answers_502(client, monkeypatch):
    from app.api import replies
    from app.db import SessionLocal
    from app.models.outbound_message import OutboundMessage

    def boom(platform, to, text, account=None):
        raise RuntimeError("telegram sendMessage returned 400")

    monkeypatch.setattr(replies.auto_reply_workflow, "_send", boom)

    user_id, event_id, candidate_id = _seed()
    response = client.post(
        f"/api/events/{event_id}/replies/send",
        json={"user_id": user_id, "candidate_id": candidate_id},
    )

    assert response.status_code == 502
    with SessionLocal() as session:
        row = session.query(OutboundMessage).one()
    assert row.status == "failed"
    assert "400" in (row.error or "")


def test_sending_another_users_candidate_is_404(client, monkeypatch):
    from app.api import replies

    monkeypatch.setattr(
        replies.auto_reply_workflow, "_send", lambda platform, to, text, account=None: {}
    )
    user_id, event_id, candidate_id = _seed()

    response = client.post(
        f"/api/events/{event_id}/replies/send",
        json={"user_id": user_id + 10_000, "candidate_id": candidate_id},
    )
    assert response.status_code == 404


def test_a_candidate_from_another_event_is_404(client, monkeypatch):
    from app.api import replies

    monkeypatch.setattr(
        replies.auto_reply_workflow, "_send", lambda platform, to, text, account=None: {}
    )
    user_id, event_id, candidate_id = _seed()
    _other_user, other_event, _ = _seed()

    response = client.post(
        f"/api/events/{other_event}/replies/send",
        json={"user_id": user_id, "candidate_id": candidate_id},
    )
    # The event belongs to the other user, so it is 404 before the candidate
    # check even runs — an id must never reveal whose row it is.
    assert response.status_code == 404
