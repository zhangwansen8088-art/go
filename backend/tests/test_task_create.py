"""Task 3: atomic task creation, idempotency keys, outbox.

PostgreSQL-backed tests reuse the real fixtures from conftest: the schema is
created by Alembic (``alembic_runner``) and the app is imported lazily after
``DATABASE_URL`` is set. ``tasks.idempotency_key`` is UNIQUE in the database;
that index — not application code — is the duplicate-prevention foundation.
"""

import pytest
from sqlalchemy import text

from app.models.task import Outbox, Task
from app.tasks import create, idempotency
from app.tasks.idempotency import PIPELINE_VERSION

GENERIC_BODY = "[2024-01-01 10:00] 张三: 你好\n"
TWO_EVENT_BODY = "[2024-01-01 10:00] 张三: 你好\n[2024-01-01 10:01] 李四: 在吗\n"


# --------------------------------------------------------------------------
# create_task: dedupe, outbox, transaction safety
# --------------------------------------------------------------------------


def test_same_key_returns_existing_task(alembic_runner, session):
    alembic_runner.upgrade("head")
    a = create.create_task(session, "event_analysis", "k1", {})
    b = create.create_task(session, "event_analysis", "k1", {})
    assert a.id == b.id
    assert session.query(Task).count() == 1


def test_task_creation_also_writes_outbox(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "event_analysis", "k2", {})
    row = session.query(Outbox).one()
    assert row.task_id == task.id
    assert row.sent_at is None
    assert row.attempts == 0
    assert row.last_error is None


def test_different_keys_create_separate_tasks(alembic_runner, session):
    alembic_runner.upgrade("head")
    a = create.create_task(session, "event_analysis", "k-a", {})
    b = create.create_task(session, "event_analysis", "k-b", {})
    assert a.id != b.id
    assert session.query(Task).count() == 2
    assert session.query(Outbox).count() == 2


def test_duplicate_does_not_poison_the_session(alembic_runner, session):
    """A lost unique-key race must leave the session usable for later writes."""
    alembic_runner.upgrade("head")
    a = create.create_task(session, "event_analysis", "dup", {})
    b = create.create_task(session, "event_analysis", "dup", {})
    assert a.id == b.id

    c = create.create_task(session, "event_analysis", "fresh", {})
    assert c.id != a.id
    assert session.query(Task).count() == 2
    assert session.query(Outbox).count() == 2


def test_lost_race_returns_existing_task_and_keeps_session_usable(
    alembic_runner, session, monkeypatch
):
    """Force the IntegrityError path: a concurrent writer commits the key
    between our pre-check and flush. create_task must return the winner and
    leave the session usable."""
    alembic_runner.upgrade("head")
    from app.db import SessionLocal
    from app.tasks import create as create_mod

    with SessionLocal() as other:
        winner = create_mod.create_task(other, "event_analysis", "race-key", {})
        other.commit()
        winner_id = winner.id

    # Make the pre-check miss exactly once so the savepoint + unique index
    # must produce (and recover from) the IntegrityError.
    real_existing = create_mod._existing
    calls = {"n": 0}

    def flaky(sess, key):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real_existing(sess, key)

    monkeypatch.setattr(create_mod, "_existing", flaky)

    got = create_mod.create_task(session, "event_analysis", "race-key", {"loser": True})
    assert got.id == winner_id
    assert calls["n"] >= 2  # pre-check missed, post-error read hit the DB

    # The session that lost the race still works.
    nxt = create_mod.create_task(session, "event_analysis", "after-race", {})
    assert nxt.id != winner_id
    assert session.query(Task).count() == 2
    assert session.query(Outbox).count() == 2


# --------------------------------------------------------------------------
# idempotency key shapes (design §6.1) — exact strings, frozen
# --------------------------------------------------------------------------


def test_idempotency_key_shapes():
    assert idempotency.event_analysis(7, "v1.0.0") == "event-analysis:7:v1.0.0"
    assert idempotency.reply_generation(7, "req-1") == "reply-generation:7:req-1"
    assert idempotency.persona_distill(3, "ab12ef") == "persona-distill:3:ab12ef"
    assert idempotency.memory_proposal(9, "x1") == "memory-proposal:9:x1"


# --------------------------------------------------------------------------
# schema: the unique index really exists and is enforced by the database
# --------------------------------------------------------------------------


def test_idempotency_key_unique_index_is_enforced_by_the_database(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    with engine.connect() as conn:
        indexdef = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = 'tasks' "
                "AND indexname = 'uidx_tasks_idempotency_key'"
            )
        ).scalar_one_or_none()

    assert indexdef is not None
    assert "UNIQUE" in indexdef
    assert "(idempotency_key)" in indexdef


def test_outbox_has_relay_columns(alembic_runner):
    alembic_runner.upgrade("head")
    from sqlalchemy import inspect

    from app.db import engine

    columns = {c["name"] for c in inspect(engine).get_columns("outbox")}
    assert {"task_id", "attempts", "last_error", "sent_at", "created_at"} <= columns


# --------------------------------------------------------------------------
# import integration: one analysis task per newly imported event
# --------------------------------------------------------------------------


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _make_source(email: str):
    from types import SimpleNamespace

    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as s:
        user = User(email=email)
        s.add(user)
        s.flush()
        source = DataSource(user_id=user.id, kind="generic_text", label="test")
        s.add(source)
        s.commit()
        return SimpleNamespace(id=source.id, user_id=source.user_id)


@pytest.fixture
def source(client):
    return _make_source("tasks@example.com")


def _post(client, body: str, source_id: int):
    return client.post(
        "/api/events/import",
        files={"file": body},
        data={"source_id": source_id},
    )


def test_import_creates_analysis_task(client, source):
    resp = _post(client, GENERIC_BODY, source.id)
    assert resp.json() == {"imported": 1, "skipped": 0}

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as s:
        task = s.query(Task).one()
        outbox = s.query(Outbox).one()
        event = s.query(Event).one()

    assert task.task_type == "event_analysis"
    assert task.idempotency_key == f"event-analysis:{event.id}:{PIPELINE_VERSION}"
    assert task.payload == {"event_id": event.id}
    assert task.status == "queued"
    assert outbox.task_id == task.id
    assert outbox.sent_at is None


def test_import_creates_one_task_per_new_event(client, source):
    resp = _post(client, TWO_EVENT_BODY, source.id)
    assert resp.json() == {"imported": 2, "skipped": 0}

    from app.db import SessionLocal

    with SessionLocal() as s:
        keys = {t.idempotency_key for t in s.query(Task)}
        assert len(keys) == 2
        assert s.query(Outbox).count() == 2


def test_reimport_does_not_create_a_second_analysis_task(client, source):
    first = _post(client, GENERIC_BODY, source.id)
    second = _post(client, GENERIC_BODY, source.id)
    assert first.json()["imported"] == 1
    assert second.json()["imported"] == 0

    from app.db import SessionLocal

    with SessionLocal() as s:
        assert s.query(Task).filter_by(task_type="event_analysis").count() == 1
        assert s.query(Outbox).count() == 1
