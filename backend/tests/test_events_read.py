"""Event read endpoints: list and detail (design §8).

These back the minimal frontend: the list is what the user watches change
from ``received`` to ``ready``, and the detail explains why no reply has been
generated yet. Both are user-scoped even though V1 has no auth header.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex}@example.com"


def _make_user_source(prefix: str) -> SimpleNamespace:
    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=_email(prefix))
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="generic_text", label="test")
        session.add(source)
        session.commit()
        return SimpleNamespace(user_id=user.id, source_id=source.id)


def _make_event(
    user_id: int,
    source_id: int,
    *,
    sender: str,
    content: str,
    status: str,
    happened_at: datetime,
    deleted: bool = False,
    sender_name: str | None = None,
) -> int:
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = Event(
            user_id=user_id,
            source_id=source_id,
            external_id=f"ext-{uuid4().hex}",
            happened_at=happened_at,
            sender=sender,
            sender_name=sender_name,
            content=content,
            status=status,
            deleted_at=(
                datetime.now(timezone.utc) if deleted else None
            ),
        )
        session.add(event)
        session.commit()
        return event.id


def _make_analysis(event_id: int, *, summary: str) -> None:
    from app.db import SessionLocal
    from app.models.event_analysis import EventAnalysis
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(
            task_type="event_analysis",
            idempotency_key=f"evt-read-{uuid4().hex}",
            payload={"event_id": event_id},
        )
        session.add(task)
        session.flush()
        session.add(
            EventAnalysis(
                event_id=event_id,
                task_id=task.id,
                summary=summary,
                intent="price_inquiry",
                provider="openai",
                model="test-model",
                pipeline_version="test-v1",
            )
        )
        session.commit()


def _make_candidates(event_id: int, contents: list[str]) -> None:
    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    request_id = str(uuid4())
    with SessionLocal() as session:
        for content in contents:
            session.add(
                ReplyCandidate(
                    event_id=event_id,
                    request_id=request_id,
                    content=content,
                    provider="openai",
                    model="test-model",
                )
            )
        session.commit()


def test_list_is_user_scoped_and_hides_deleted(client):
    mine = _make_user_source("mine")
    theirs = _make_user_source("theirs")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)

    older = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="older",
        status="ready",
        happened_at=base,
    )
    newer = _make_event(
        mine.user_id,
        mine.source_id,
        sender="B",
        content="newer",
        status="received",
        happened_at=base + timedelta(minutes=1),
    )
    _make_event(
        mine.user_id,
        mine.source_id,
        sender="C",
        content="deleted",
        status="ready",
        happened_at=base + timedelta(minutes=2),
        deleted=True,
    )
    _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="D",
        content="other user",
        status="ready",
        happened_at=base + timedelta(minutes=3),
    )

    response = client.get(f"/api/events?user_id={mine.user_id}")
    assert response.status_code == 200
    body = response.json()
    assert [row["id"] for row in body] == [newer, older]
    assert body[0]["analysis_status"] == "received"
    assert body[1]["analysis_status"] == "ready"

    # ``user_id`` is not optional: a bare listing does not exist.
    assert client.get("/api/events").status_code == 422


def test_list_filters_by_status(client):
    mine = _make_user_source("filter")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    ready = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="ready",
        status="ready",
        happened_at=base,
    )
    _make_event(
        mine.user_id,
        mine.source_id,
        sender="B",
        content="received",
        status="received",
        happened_at=base + timedelta(minutes=1),
    )

    response = client.get(f"/api/events?user_id={mine.user_id}&status=ready")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [ready]


def test_detail_carries_analysis_and_candidate_count(client):
    mine = _make_user_source("detail")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="message",
        status="ready",
        happened_at=datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc),
    )
    _make_analysis(event_id, summary="客户询问价格。")
    _make_candidates(event_id, ["回复一", "回复二"])

    response = client.get(f"/api/events/{event_id}?user_id={mine.user_id}")
    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "message"
    assert body["analysis_status"] == "ready"
    assert body["has_analysis"] is True
    assert body["analysis"]["summary"] == "客户询问价格。"
    assert body["analysis"]["intent"] == "price_inquiry"
    assert body["candidate_count"] == 2
    assert body["has_candidates"] is True


def test_detail_hides_other_users_and_deleted_events(client):
    mine = _make_user_source("owner")
    theirs = _make_user_source("stranger")
    base = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)

    other = _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="B",
        content="not yours",
        status="ready",
        happened_at=base,
    )
    deleted = _make_event(
        mine.user_id,
        mine.source_id,
        sender="C",
        content="gone",
        status="ready",
        happened_at=base + timedelta(minutes=1),
        deleted=True,
    )

    # Another user's event and a missing event are indistinguishable.
    assert (
        client.get(f"/api/events/{other}?user_id={mine.user_id}").status_code
        == 404
    )
    assert (
        client.get(f"/api/events/{deleted}?user_id={mine.user_id}").status_code
        == 404
    )
    # ``user_id`` is required on the detail lookup too.
    assert client.get(f"/api/events/{other}").status_code == 422


# --------------------------------------------------------------------------
# DELETE /api/events/{id} — soft delete (design §8)
# --------------------------------------------------------------------------


def _base_time() -> datetime:
    return datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)


def test_owner_soft_deletes_event_and_it_disappears(client):
    mine = _make_user_source("delete")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="remove me",
        status="ready",
        happened_at=_base_time(),
    )

    response = client.delete(f"/api/events/{event_id}?user_id={mine.user_id}")
    assert response.status_code in (200, 204)

    # Gone from the list and from the detail route.
    listed = client.get(f"/api/events?user_id={mine.user_id}").json()
    assert all(row["id"] != event_id for row in listed)
    assert (
        client.get(f"/api/events/{event_id}?user_id={mine.user_id}").status_code
        == 404
    )


def test_soft_delete_sets_deleted_at_and_keeps_candidates(client):
    """Candidates/analysis rows stay in the table; only their event goes away."""
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.reply_candidate import ReplyCandidate
    from sqlalchemy import func, select

    mine = _make_user_source("soft")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="keep rows",
        status="ready",
        happened_at=_base_time(),
    )
    _make_candidates(event_id, ["回复一", "回复二"])

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code in (200, 204)

    with SessionLocal() as session:
        event = session.get(Event, event_id)
        assert event is not None
        assert event.deleted_at is not None
        remaining = session.execute(
            select(func.count())
            .select_from(ReplyCandidate)
            .where(ReplyCandidate.event_id == event_id)
        ).scalar_one()
    assert remaining == 2

    # The reply routes now treat the event as missing.
    assert (
        client.get(f"/api/events/{event_id}/replies?user_id={mine.user_id}").status_code
        == 404
    )


def test_deleting_twice_is_404(client):
    mine = _make_user_source("twice")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="delete twice",
        status="ready",
        happened_at=_base_time(),
    )

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code in (200, 204)
    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code == 404


def test_delete_other_users_event_is_404_and_untouched(client):
    mine = _make_user_source("del-owner")
    theirs = _make_user_source("del-stranger")
    event_id = _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="B",
        content="not yours to delete",
        status="ready",
        happened_at=_base_time(),
    )

    assert client.delete(f"/api/events/{event_id}?user_id={mine.user_id}").status_code == 404

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        assert session.get(Event, event_id).deleted_at is None


def test_delete_requires_user_id(client):
    mine = _make_user_source("del-nouser")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="needs a user",
        status="ready",
        happened_at=_base_time(),
    )
    assert client.delete(f"/api/events/{event_id}").status_code == 422


# --------------------------------------------------------------------------
# POST /api/events/{id}/analyze — retry a failed analysis (the dead-end fix)
# --------------------------------------------------------------------------


def _seed_failed_analysis(event_id: int) -> int:
    """Leave the event's analysis task exactly as a terminal failure does.

    One ``failed`` task under the canonical idempotency key, at its attempt
    cap, with the matching outbox row already sent — so a naive re-enqueue
    would just hand this row back and do nothing.
    """
    from app.db import SessionLocal
    from app.models.task import Outbox, Task
    from app.tasks import idempotency

    key = idempotency.event_analysis(event_id, idempotency.PIPELINE_VERSION)
    with SessionLocal() as session:
        task = Task(
            task_type="event_analysis",
            idempotency_key=key,
            payload={"event_id": event_id},
            status="failed",
            attempts=3,
            error="PermanentTaskError: analysis response was not valid JSON",
            finished_at=datetime.now(timezone.utc),
        )
        session.add(task)
        session.flush()
        session.add(
            Outbox(
                task_id=task.id,
                attempts=0,
                sent_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        return task.id


def test_reanalyze_rearms_the_failed_task_and_a_second_attempt_runs(client, monkeypatch):
    """The core requirement: a second manual attempt must actually run."""
    from app import model_gateway, worker
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.task import Outbox, Task
    from sqlalchemy import func, select

    mine = _make_user_source("reanalyze")
    event_id = _make_event(
        mine.user_id,
        mine.source_id,
        sender="A",
        content="重新分析我",
        status="analysis_failed",
        happened_at=_base_time(),
    )
    task_id = _seed_failed_analysis(event_id)

    response = client.post(
        f"/api/events/{event_id}/analyze", params={"user_id": mine.user_id}
    )
    assert response.status_code == 202, response.text
    assert response.json() == {"task_id": task_id, "status": "queued"}

    # The canonical row was re-armed in place (no duplicate task), with a full
    # budget, no leftover error, and a delivery waiting to go out again.
    with SessionLocal() as session:
        task = session.get(Task, task_id)
        assert task.status == "queued"
        assert task.attempts == 0
        assert task.error is None
        assert task.finished_at is None
        assert task.lease_until is None
        outbox = session.execute(
            select(Outbox).where(Outbox.task_id == task_id)
        ).scalar_one()
        assert outbox.sent_at is None
        duplicates = session.execute(
            select(func.count())
            .select_from(Task)
            .where(Task.idempotency_key == task.idempotency_key)
        ).scalar_one()
        assert duplicates == 1

    # A real worker iteration on the re-armed row succeeds.
    monkeypatch.setattr(
        model_gateway,
        "generate",
        lambda system, user, **kw: model_gateway.ModelResult(
            content='{"summary": "重新分析成功。", "intent": "重试"}',
            provider="fake",
            model="fake",
            input_tokens=3,
            output_tokens=2,
        ),
    )
    with SessionLocal() as session:
        assert worker.process_one(session, "w1") is True

    with SessionLocal() as session:
        assert session.get(Event, event_id).status == "ready"
        assert session.get(Task, task_id).status == "succeeded"

    detail = client.get(
        f"/api/events/{event_id}", params={"user_id": mine.user_id}
    ).json()
    assert detail["analysis_status"] == "ready"
    assert detail["has_analysis"] is True
    assert detail["analysis"]["summary"] == "重新分析成功。"


def test_reanalyze_is_user_scoped_and_rejects_other_statuses(client):
    mine = _make_user_source("rean-owner")
    theirs = _make_user_source("rean-stranger")
    base = _base_time()

    other_failed = _make_event(
        theirs.user_id,
        theirs.source_id,
        sender="B",
        content="not yours",
        status="analysis_failed",
        happened_at=base,
    )
    other_task = _seed_failed_analysis(other_failed)

    deleted = _make_event(
        mine.user_id,
        mine.source_id,
        sender="C",
        content="gone",
        status="analysis_failed",
        happened_at=base,
        deleted=True,
    )

    ready = _make_event(
        mine.user_id,
        mine.source_id,
        sender="D",
        content="already analyzed",
        status="ready",
        happened_at=base + timedelta(minutes=1),
    )

    # Another user's event, and a deleted one, are indistinguishable 404s.
    assert (
        client.post(
            f"/api/events/{other_failed}/analyze", params={"user_id": mine.user_id}
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/events/{deleted}/analyze", params={"user_id": mine.user_id}
        ).status_code
        == 404
    )
    # A ready event is a 409 — there is nothing to retry.
    assert (
        client.post(
            f"/api/events/{ready}/analyze", params={"user_id": mine.user_id}
        ).status_code
        == 409
    )
    # ``user_id`` is required, as on every other route.
    assert client.post(f"/api/events/{ready}/analyze").status_code == 422

    # None of the rejected calls touched the other user's task.
    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        row = session.get(Task, other_task)
        assert row.status == "failed"
        assert row.attempts == 3


# --------------------------------------------------------------------------
# conversation view: one thread per sender
# --------------------------------------------------------------------------


def test_events_can_be_filtered_by_sender(client):
    ids = _make_user_source("filt")
    now = datetime.now(timezone.utc)
    _make_event(ids.user_id, ids.source_id, sender="阿明", content="一",
                status="ready", happened_at=now)
    _make_event(ids.user_id, ids.source_id, sender="阿强", content="二",
                status="ready", happened_at=now)

    body = client.get(
        "/api/events", params={"user_id": ids.user_id, "sender": "阿明"}
    ).json()

    assert [row["sender"] for row in body] == ["阿明"]


def test_conversations_group_by_sender_newest_first(client):
    ids = _make_user_source("conv")
    now = datetime.now(timezone.utc)
    _make_event(ids.user_id, ids.source_id, sender="阿明", content="早",
                status="ready", happened_at=now - timedelta(hours=2))
    _make_event(ids.user_id, ids.source_id, sender="阿明", content="晚",
                status="ready", happened_at=now)
    _make_event(ids.user_id, ids.source_id, sender="阿强", content="昨天",
                status="ready", happened_at=now - timedelta(days=1))

    body = client.get("/api/conversations", params={"user_id": ids.user_id}).json()

    assert [row["key"] for row in body] == ["阿明", "阿强"]
    assert body[0]["display"] == "阿明" and body[0]["is_group"] is False
    first = body[0]
    assert first["count"] == 2
    assert first["last_preview"] == "晚"
    assert first["platform"] == "generic_text"


def test_conversations_skip_deleted_events(client):
    ids = _make_user_source("convdel")
    now = datetime.now(timezone.utc)
    _make_event(ids.user_id, ids.source_id, sender="阿明", content="活的",
                status="ready", happened_at=now)
    _make_event(ids.user_id, ids.source_id, sender="阿明", content="删了",
                status="ready", happened_at=now, deleted=True)

    body = client.get("/api/conversations", params={"user_id": ids.user_id}).json()

    assert body[0]["count"] == 1
    assert body[0]["last_preview"] == "活的"


def test_a_group_is_its_own_conversation(client):
    """One person in a group and in a DM is two conversations, not one."""
    ids = _make_user_source("grp")
    now = datetime.now(timezone.utc)
    _make_event(ids.user_id, ids.source_id, sender="42", content="群里说的话",
                status="ready", happened_at=now)
    _make_event(ids.user_id, ids.source_id, sender="42", content="私聊的话",
                status="ready", happened_at=now - timedelta(minutes=5))
    # Mark the first one as having come from a group.
    from app.db import SessionLocal
    from app.models.event import Event
    from sqlalchemy import select

    with SessionLocal() as session:
        event = session.execute(
            select(Event).where(Event.content == "群里说的话")
        ).scalar_one()
        event.chat_id = "-1001234"
        event.chat_title = "家庭群"
        session.commit()

    body = client.get("/api/conversations", params={"user_id": ids.user_id}).json()
    keys = [row["key"] for row in body]
    assert keys == ["-1001234", "42"]
    group = body[0]
    assert group["display"] == "家庭群" and group["is_group"] is True
    assert body[1]["is_group"] is False


def test_events_can_be_filtered_by_chat(client):
    ids = _make_user_source("grpfilter")
    now = datetime.now(timezone.utc)
    group_event = _make_event(ids.user_id, ids.source_id, sender="42",
                              content="群里的", status="ready", happened_at=now)
    _make_event(ids.user_id, ids.source_id, sender="42", content="私聊的",
                status="ready", happened_at=now)
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        session.get(Event, group_event).chat_id = "-1009999"
        session.commit()

    grouped = client.get(
        "/api/events", params={"user_id": ids.user_id, "chat_id": "-1009999"}
    ).json()
    assert [row["content"] for row in grouped] == ["群里的"]

    private = client.get(
        "/api/events", params={"user_id": ids.user_id, "sender": "42"}
    ).json()
    assert [row["content"] for row in private] == ["私聊的"]


def test_list_returns_the_sender_name_when_known(client):
    account = _make_user_source("named")
    now = datetime.now(timezone.utc)
    _make_event(
        account.user_id,
        account.source_id,
        sender="15551234567",
        sender_name="张三",
        content="名字应该出现",
        status="ready",
        happened_at=now,
    )

    rows = client.get(f"/api/events?user_id={account.user_id}").json()

    assert rows[0]["sender"] == "15551234567"
    assert rows[0]["sender_name"] == "张三"


def test_delete_soft_deletes_and_hides_the_event(client):
    account = _make_user_source("del")
    now = datetime.now(timezone.utc)
    event_id = _make_event(
        account.user_id,
        account.source_id,
        sender="甲",
        content="要删的消息",
        status="ready",
        happened_at=now,
    )

    response = client.request(
        "DELETE", f"/api/events/{event_id}?user_id={account.user_id}"
    )
    assert response.status_code == 204

    listed = client.get(f"/api/events?user_id={account.user_id}").json()
    assert [row["id"] for row in listed] == []
    assert (
        client.get(
            f"/api/events/{event_id}?user_id={account.user_id}"
        ).status_code
        == 404
    )
    # Deleting twice must not pretend the second delete worked.
    again = client.request(
        "DELETE", f"/api/events/{event_id}?user_id={account.user_id}"
    )
    assert again.status_code == 404


def test_delete_cannot_reach_another_accounts_event(client):
    owner = _make_user_source("owner")
    other = _make_user_source("other")
    now = datetime.now(timezone.utc)
    event_id = _make_event(
        owner.user_id,
        owner.source_id,
        sender="甲",
        content="别人的消息",
        status="ready",
        happened_at=now,
    )

    response = client.request(
        "DELETE", f"/api/events/{event_id}?user_id={other.user_id}"
    )
    assert response.status_code == 404

    listed = client.get(f"/api/events?user_id={owner.user_id}").json()
    assert [row["id"] for row in listed] == [event_id]


def test_detail_names_the_source_not_just_its_id(client):
    account = _make_user_source("srcinfo")
    event_id = _make_event(
        account.user_id,
        account.source_id,
        sender="甲",
        content="来源信息",
        status="ready",
        happened_at=datetime.now(timezone.utc),
    )

    detail = client.get(f"/api/events/{event_id}?user_id={account.user_id}").json()

    assert detail["source_id"] == account.source_id
    assert detail["source_kind"] == "generic_text"
    assert detail["source_label"] == "test"


def test_list_rows_name_the_source(client):
    account = _make_user_source("srclist")
    _make_event(
        account.user_id,
        account.source_id,
        sender="甲",
        content="带来源",
        status="ready",
        happened_at=datetime.now(timezone.utc),
    )

    rows = client.get(f"/api/events?user_id={account.user_id}").json()

    assert rows[0]["source_kind"] == "generic_text"
    assert rows[0]["source_label"] == "test"
