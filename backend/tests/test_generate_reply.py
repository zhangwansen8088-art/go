"""Task 8: reply candidate generation and feedback.

Contract requirements pinned by the brief:

1. **``request_id`` is server-generated.** Two "generate" presses produce two
   different request ids — and therefore two candidate sets. That is the
   intended way to regenerate; the client never supplies an id.
2. **A duplicate candidate must not fail the batch.** The dedupe mechanism is
   the ``uq_candidates_content`` unique index (``md5(content)``) combined
   with ``ON CONFLICT DO NOTHING`` — *not* an application pre-check. A model
   that returns three candidates where two are identical stores two rows.
3. **``action == "edited"`` requires ``final_content``.** An edit with no
   text tells you nothing later, so it is rejected with 422.
4. **Feedback never creates a memory.** Recording ``accepted``/``edited``
   feedback writes one ``reply_feedback`` row, one ``memory_proposal`` task and
   its outbox row; ``rejected``/``regenerated`` write only the feedback row.
   No ``memory*`` table grows: the proposal workflow is the only producer of
   proposals, and approval is the only writer of ``memories``.
5. **Feedback is tied to the candidate's event.** An unknown candidate id is
   rejected (404), and a mismatched explicit ``event_id`` is rejected (422).
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, select, text

from app import model_gateway, worker
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.memory import Memory
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.models.source import DataSource
from app.models.task import Task
from app.models.user import User
from app.super_agent import orchestrator
from app.super_agent.workflows.generate_reply import (
    _MEMORY_HEADER,
    build_memory_section,
    build_user_prompt,
)
from app.tasks import create, idempotency

REQUEST_ONE = "11111111-1111-1111-1111-111111111111"


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed_user_source(session) -> tuple[User, DataSource]:
    user = User(email=f"replies-{datetime.now().timestamp()}@example.com")
    session.add(user)
    session.flush()
    source = DataSource(user_id=user.id, kind="generic_text", label="test")
    session.add(source)
    session.flush()
    return user, source


def _seed_event(closing_session, *, status="ready", content="明天下午三点能见面吗？"):
    with closing_session() as session:
        user, source = _seed_user_source(session)
        event = Event(
            user_id=user.id,
            source_id=source.id,
            external_id=None,
            happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
            sender="张三",
            content=content,
            status=status,
        )
        session.add(event)
        session.commit()
        return SimpleNamespace(id=event.id, user_id=user.id, content=content)


@pytest.fixture
def ready_event(client):
    from app.db import SessionLocal

    return _seed_event(SessionLocal, status="ready")


@pytest.fixture
def candidate(client):
    """One stored candidate row, ready for the feedback endpoint."""
    from app.db import SessionLocal

    event = _seed_event(SessionLocal, status="ready")
    with SessionLocal() as session:
        row = ReplyCandidate(
            event_id=event.id,
            request_id=REQUEST_ONE,
            content="好的，明天下午三点见。",
            provider="fake-provider",
            model="fake-model-1",
            input_tokens=11,
            output_tokens=5,
        )
        session.add(row)
        session.commit()
        return SimpleNamespace(
            id=row.id, event_id=event.id, user_id=event.user_id, content=row.content
        )


@pytest.fixture
def other_event(client):
    from app.db import SessionLocal

    return _seed_event(SessionLocal, status="ready", content="另一条消息")


def _make_event(session, *, status="ready", content="明天下午三点能见面吗？"):
    user, source = _seed_user_source(session)
    event = Event(
        user_id=user.id,
        source_id=source.id,
        external_id=None,
        happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
        sender="张三",
        content=content,
        status=status,
    )
    session.add(event)
    session.flush()
    return event


def _make_task(session, event, request_id=REQUEST_ONE):
    return create.create_task(
        session,
        "reply_generation",
        idempotency.reply_generation(event.id, request_id),
        {"event_id": event.id, "request_id": request_id},
    )


def _make_memory(
    session,
    user_id: int,
    content: str,
    *,
    approved_at: datetime | None = None,
    archived: bool = False,
) -> Memory:
    """One approved memory row; ``archived=True`` is the soft-delete detach."""
    memory = Memory(
        user_id=user_id,
        content=content,
        source_event_ids=[],
        approved_at=approved_at or datetime.now(timezone.utc),
        archived_at=datetime.now(timezone.utc) if archived else None,
    )
    session.add(memory)
    session.flush()
    return memory


def _result(candidates, *, provider="fake-provider", model="fake-model-1"):
    return model_gateway.ModelResult(
        content=json.dumps(candidates),
        provider=provider,
        model=model,
        input_tokens=23,
        output_tokens=17,
    )


@pytest.fixture
def fake_gateway(monkeypatch):
    calls = []

    def fake(system: str, user: str, **kwargs):
        calls.append((system, user))
        return _result(["候选一", "候选二", "候选三"])

    monkeypatch.setattr(model_gateway, "generate", fake)
    return calls


@pytest.fixture
def gateway_returning_duplicates(monkeypatch):
    """Three candidates, two of them byte-identical.

    There is deliberately no pre-check in the workflow: the unique index plus
    ``ON CONFLICT DO NOTHING`` must be what makes this a two-row insert.
    """

    def fake(system: str, user: str, **kwargs):
        return _result(["完全一样", "完全一样", "换一个说法"])

    monkeypatch.setattr(model_gateway, "generate", fake)


def _fresh(session, model, pk):
    session.expire_all()
    return session.get(model, pk)


# --------------------------------------------------------------------------
# server-generated request ids allow regeneration
# --------------------------------------------------------------------------


def test_new_request_id_allows_regeneration(client, ready_event):
    first = client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id})
    second = client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id})

    assert first.status_code in (200, 202)
    assert second.status_code in (200, 202)
    first_body, second_body = first.json(), second.json()
    assert first_body["request_id"] != second_body["request_id"]
    assert first_body["task_id"] != second_body["task_id"]


def test_each_generation_queues_its_own_task(client, ready_event):
    first = client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).json()
    second = client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).json()

    from app.db import SessionLocal

    with SessionLocal() as session:
        tasks = session.execute(
            select(Task).where(Task.task_type == "reply_generation")
        ).scalars().all()

    assert len(tasks) == 2
    assert {t.id for t in tasks} == {first["task_id"], second["task_id"]}
    assert {t.status for t in tasks} == {"queued"}
    keys = {t.idempotency_key for t in tasks}
    assert keys == {
        idempotency.reply_generation(ready_event.id, first["request_id"]),
        idempotency.reply_generation(ready_event.id, second["request_id"]),
    }


def test_post_replies_unknown_event_is_404(client):
    response = client.post("/api/events/999999/replies", params={"user_id": 1})
    assert response.status_code == 404


def test_two_requests_produce_two_candidate_sets(
    alembic_runner, session, ready_event, fake_gateway
):
    """The end-to-end regeneration guarantee: two presses -> two sets."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as fresh_client:
        first = fresh_client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).json()
        second = fresh_client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).json()

    # Run both queued generation tasks.
    assert worker.process_one(session, "w1") is True
    assert worker.process_one(session, "w1") is True

    rows = session.execute(select(ReplyCandidate)).scalars().all()
    by_request: dict[str, list[str]] = {}
    for row in rows:
        by_request.setdefault(row.request_id, []).append(row.content)

    assert set(by_request) == {first["request_id"], second["request_id"]}
    assert all(len(contents) == 3 for contents in by_request.values())


# --------------------------------------------------------------------------
# GET candidates
# --------------------------------------------------------------------------


def test_get_replies_returns_candidates(client, ready_event):
    from app.db import SessionLocal

    with SessionLocal() as session:
        session.add_all(
            [
                ReplyCandidate(
                    event_id=ready_event.id,
                    request_id=REQUEST_ONE,
                    content="第一版",
                    provider="p",
                    model="m",
                ),
                ReplyCandidate(
                    event_id=ready_event.id,
                    request_id=REQUEST_ONE,
                    content="第二版",
                    provider="p",
                    model="m",
                ),
            ]
        )
        session.commit()

    response = client.get(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id})
    assert response.status_code == 200
    body = response.json()
    assert [item["content"] for item in body] == ["第一版", "第二版"]
    assert all(item["request_id"] == REQUEST_ONE for item in body)
    assert all(item["event_id"] == ready_event.id for item in body)


def test_get_replies_exposes_used_memory_ids(client, ready_event):
    """The memory→reply trace must be readable through the API.

    ``used_memory_ids`` records which approved memories the prompt carried;
    without it in the response the feature is auditable only via SQL.
    """
    from app.db import SessionLocal

    with SessionLocal() as session:
        session.add(
            ReplyCandidate(
                event_id=ready_event.id,
                request_id=REQUEST_ONE,
                content="引用了记忆的候选",
                provider="p",
                model="m",
                used_memory_ids=[11, 12],
            )
        )
        session.commit()

    body = client.get(
        f"/api/events/{ready_event.id}/replies",
        params={"user_id": ready_event.user_id},
    ).json()
    assert len(body) == 1
    assert body[0]["used_memory_ids"] == [11, 12]


def test_get_replies_unknown_event_is_404(client):
    assert client.get("/api/events/999999/replies", params={"user_id": 1}).status_code == 404


def test_get_replies_filters_by_request_id(client, ready_event):
    """The ``Location`` header advertises ``?request_id=``; honour it."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        session.add_all(
            [
                ReplyCandidate(
                    event_id=ready_event.id,
                    request_id="req-a",
                    content="A1",
                    provider="p",
                    model="m",
                ),
                ReplyCandidate(
                    event_id=ready_event.id,
                    request_id="req-a",
                    content="A2",
                    provider="p",
                    model="m",
                ),
                ReplyCandidate(
                    event_id=ready_event.id,
                    request_id="req-b",
                    content="B1",
                    provider="p",
                    model="m",
                ),
            ]
        )
        session.commit()

    everything = client.get(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).json()
    assert {item["content"] for item in everything} == {"A1", "A2", "B1"}

    only_a = client.get(
        f"/api/events/{ready_event.id}/replies",
        params={"user_id": ready_event.user_id, "request_id": "req-a"},
    ).json()
    assert [item["content"] for item in only_a] == ["A1", "A2"]
    assert {item["request_id"] for item in only_a} == {"req-a"}

    none = client.get(
        f"/api/events/{ready_event.id}/replies",
        params={"user_id": ready_event.user_id, "request_id": "missing"},
    ).json()
    assert none == []


def test_soft_deleted_event_replies_are_not_visible(client, ready_event):
    from app.db import SessionLocal

    with SessionLocal() as session:
        event = session.get(Event, ready_event.id)
        event.deleted_at = datetime.now(timezone.utc)
        session.add(
            ReplyCandidate(
                event_id=event.id,
                request_id=REQUEST_ONE,
                content="隐藏",
                provider="p",
                model="m",
            )
        )
        session.commit()

    assert client.get(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).status_code == 404
    assert client.post(f"/api/events/{ready_event.id}/replies", params={"user_id": ready_event.user_id}).status_code == 404


# --------------------------------------------------------------------------
# the duplicate-candidate path
# --------------------------------------------------------------------------


def test_duplicate_candidate_content_does_not_fail_batch(
    alembic_runner, session, gateway_returning_duplicates
):
    """Model returns 3 candidates, 2 identical -> 2 rows, not an error."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    session.commit()

    outcome = orchestrator.run(session, task)
    session.commit()

    rows = session.execute(select(ReplyCandidate)).scalars().all()
    assert sorted(row.content for row in rows) == ["完全一样", "换一个说法"]
    assert len(rows) == 2
    assert outcome.details.skipped == 1
    assert len(outcome.details.candidate_ids) == 2


def test_redelivery_does_not_duplicate_candidates(
    alembic_runner, session, fake_gateway
):
    """Running the same task twice leaves the candidate set unchanged."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id = task.id
    session.commit()

    orchestrator.run(session, task)
    session.commit()

    from app.db import SessionLocal

    with SessionLocal() as other:
        replay = other.get(Task, task_id)
        orchestrator.run(other, replay)
        other.commit()

    rows = session.execute(select(ReplyCandidate)).scalars().all()
    assert len(rows) == 3
    assert sorted(row.content for row in rows) == ["候选一", "候选三", "候选二"]


def test_uq_candidates_content_index_is_a_unique_md5_index(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    with engine.connect() as conn:
        indexdef = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = 'reply_candidates' "
                "AND indexname = 'uq_candidates_content'"
            )
        ).scalar_one()

    assert "UNIQUE INDEX" in indexdef
    assert "md5(content)" in indexdef
    assert "event_id, request_id" in indexdef


def test_duplicate_content_is_a_real_constraint(alembic_runner, session):
    """Without ON CONFLICT the index must reject the second identical row.

    This is the proof that the workflow's skip is the unique index doing the
    work, not an application-level pre-check.
    """
    from sqlalchemy.exc import IntegrityError

    alembic_runner.upgrade("head")
    event = _make_event(session)
    session.commit()

    insert = ReplyCandidate(
        event_id=event.id,
        request_id=REQUEST_ONE,
        content="一字不差",
        provider="p",
        model="m",
    )
    session.add(insert)
    session.commit()

    session.add(
        ReplyCandidate(
            event_id=event.id,
            request_id=REQUEST_ONE,
            content="一字不差",
            provider="p",
            model="m",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_migration_round_trip(alembic_runner):
    """0004 upgrades, downgrades to 0003 and re-upgrades cleanly."""
    from app.db import engine

    alembic_runner.upgrade("head")
    assert {"reply_candidates", "reply_feedback"} <= set(
        inspect(engine).get_table_names()
    )

    alembic_runner.downgrade("0003")
    remaining = set(inspect(engine).get_table_names())
    assert "reply_candidates" not in remaining
    assert "reply_feedback" not in remaining

    alembic_runner.upgrade("head")
    assert {"reply_candidates", "reply_feedback"} <= set(
        inspect(engine).get_table_names()
    )


# --------------------------------------------------------------------------
# the workflow itself
# --------------------------------------------------------------------------


def test_workflow_stores_candidates_with_accounting(
    alembic_runner, session, fake_gateway
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    session.commit()

    result = orchestrator.run(session, task)
    session.commit()

    rows = session.execute(select(ReplyCandidate)).scalars().all()
    assert sorted(row.content for row in rows) == ["候选一", "候选三", "候选二"]
    for row in rows:
        assert row.event_id == event.id
        assert row.request_id == REQUEST_ONE
        assert row.provider == "fake-provider"
        assert row.model == "fake-model-1"
        assert row.input_tokens == 23
        assert row.output_tokens == 17
        assert row.used_memory_ids == []
    assert result.task_type == "reply_generation"
    assert result.result_ref == f"reply_candidates:{event.id}:{REQUEST_ONE}"


def test_prompt_carries_message_and_analysis(alembic_runner, session, fake_gateway):
    alembic_runner.upgrade("head")
    event = _make_event(session, content="周五之前把方案发我")
    session.add(
        EventAnalysis(
            event_id=event.id,
            task_id=_make_task(session, event).id,
            summary="对方要求周五前交方案。",
            intent="催进度",
            provider="p",
            model="m",
            pipeline_version="v1.0.0",
        )
    )
    session.flush()
    task = create.create_task(
        session,
        "reply_generation",
        idempotency.reply_generation(event.id, "req-prompt"),
        {"event_id": event.id, "request_id": "req-prompt"},
    )
    session.commit()

    orchestrator.run(session, task)

    system, user = fake_gateway[0]
    assert "json" in system.lower()
    assert "周五之前把方案发我" in user
    assert "对方要求周五前交方案。" in user
    assert "催进度" in user


def test_prompt_without_analysis_is_two_lines(alembic_runner, session):
    """An unanalyzed event degrades to exactly sender + message, no placeholders."""
    alembic_runner.upgrade("head")
    event = _make_event(session, content="还没分析也要能生成")
    session.commit()

    prompt = build_user_prompt(event, None)

    assert prompt == "sender: 张三\nmessage: 还没分析也要能生成"
    assert len(prompt.splitlines()) == 2
    assert "summary:" not in prompt
    assert "intent:" not in prompt


def test_null_summary_is_not_rendered_in_prompt(alembic_runner, session):
    """A missing summary must not surface as the literal string ``None``."""
    alembic_runner.upgrade("head")
    event = _make_event(session, content="内容")
    session.commit()

    analysis = SimpleNamespace(summary=None, intent="问进度")

    prompt = build_user_prompt(event, analysis)

    assert "None" not in prompt
    assert "summary:" not in prompt
    assert "intent: 问进度" in prompt
    assert len(prompt.splitlines()) == 3


# --------------------------------------------------------------------------
# approved memories reach the prompt (design §9.1 / §11.10)
# --------------------------------------------------------------------------


def test_generation_renders_approved_memories_and_records_ids(
    alembic_runner, session, fake_gateway
):
    """Two approved memories are sent and recorded; detaching one drops it.

    This is the acceptance criterion for the memory half of the product: a
    user who approves a memory sees it change the reply, and ``used_memory_ids``
    names exactly the memories whose text was sent.
    """
    alembic_runner.upgrade("head")
    event = _make_event(session, content="下周的安排是什么？")
    first = _make_memory(session, event.user_id, "用户每周一上午开周会。")
    second = _make_memory(session, event.user_id, "用户习惯用中文沟通。")
    session.commit()

    task = _make_task(session, event, request_id="mem-accept")
    orchestrator.run(session, task)
    session.commit()

    system, _user = fake_gateway[0]
    assert "用户每周一上午开周会。" in system
    assert "用户习惯用中文沟通。" in system
    for row in session.execute(select(ReplyCandidate)).scalars():
        assert sorted(row.used_memory_ids) == sorted([first.id, second.id])

    # Detach one: archive it and generate again under a new request id.
    first_row = session.get(Memory, first.id)
    first_row.archived_at = datetime.now(timezone.utc)
    session.commit()

    task_two = _make_task(session, event, request_id="mem-after-detach")
    orchestrator.run(session, task_two)
    session.commit()

    system_two, _user = fake_gateway[-1]
    assert "用户每周一上午开周会。" not in system_two
    assert "用户习惯用中文沟通。" in system_two

    second_set = session.execute(
        select(ReplyCandidate).where(
            ReplyCandidate.request_id == "mem-after-detach"
        )
    ).scalars().all()
    assert second_set
    for row in second_set:
        assert row.used_memory_ids == [second.id]


def test_no_memories_means_no_section_and_empty_ids(alembic_runner, session):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    session.commit()

    section, ids = build_memory_section(session, event.user_id)

    assert section == ""
    assert ids == []


def test_archived_and_foreign_memories_are_never_rendered(
    alembic_runner, session
):
    """Only this user's non-archived approved memories are eligible.

    ``memories.approved_at`` is ``NOT NULL`` in the schema, so every row is by
    definition approved; the two ways a row can still be ineligible are being
    archived and belonging to another user.
    """
    alembic_runner.upgrade("head")
    event = _make_event(session)
    _make_memory(session, event.user_id, "我的已批准记忆")
    _make_memory(session, event.user_id, "已归档记忆", archived=True)
    other_user, _ = _seed_user_source(session)
    _make_memory(session, other_user.id, "别人的记忆")
    session.commit()

    section, ids = build_memory_section(session, event.user_id)

    assert "我的已批准记忆" in section
    assert "已归档记忆" not in section
    assert "别人的记忆" not in section
    assert len(ids) == 1


def test_memory_section_is_budgeted_and_records_only_rendered_ids(
    alembic_runner, session
):
    """Over-budget memories are dropped at a boundary; only sent ids count."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    # Three long memories; a small budget fits the header and one memory.
    contents = [
        "第一条记忆" + "甲" * 40,
        "第二条记忆" + "乙" * 40,
        "第三条记忆" + "丙" * 40,
    ]
    memories = [_make_memory(session, event.user_id, text) for text in contents]
    session.commit()

    budget = len(_MEMORY_HEADER) + len(contents[0]) + 10
    section, ids = build_memory_section(session, event.user_id, budget=budget)

    assert len(section) <= budget
    assert section.startswith(_MEMORY_HEADER)
    # Every recorded id belongs to text that is in the section.
    by_id = {memory.id: memory.content for memory in memories}
    for memory_id in ids:
        assert by_id[memory_id][:15] in section
    # A memory that did not fit is neither rendered nor recorded.
    for memory in memories:
        if memory.id not in ids:
            assert memory.content not in section
    assert len(ids) < len(memories)


def test_memory_section_uses_newest_first(alembic_runner, session):
    """V1 orders by recency, newest first — no relevance ranking (documented)."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    older = _make_memory(
        session,
        event.user_id,
        "较旧的记忆",
        approved_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    newer = _make_memory(
        session,
        event.user_id,
        "较新的记忆",
        approved_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    session.commit()

    section, ids = build_memory_section(session, event.user_id)

    # Both fit; the newer appears first.
    assert ids == [newer.id, older.id]
    assert section.index("较新的记忆") < section.index("较旧的记忆")


def test_relevant_memory_is_promoted_over_a_newer_unrelated_one(
    alembic_runner, session
):
    """With a query, overlap beats recency — that is the point of ranking."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    relevant_old = _make_memory(
        session,
        event.user_id,
        "外婆爱吃甜食，尤其是桂花糕",
        approved_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    newer_other = _make_memory(
        session,
        event.user_id,
        "外婆每天早起去公园走路",
        approved_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    session.commit()

    section, ids = build_memory_section(
        session, event.user_id, query="外婆说想吃桂花糕，我周末带点过去"
    )

    assert ids == [relevant_old.id, newer_other.id]
    assert section.index("桂花糕") < section.index("公园")


def test_unmatched_memories_still_fill_the_budget_by_recency(
    alembic_runner, session
):
    """A newly approved memory must reach the next generation even with no
    lexical overlap: unrelevant rows are kept, ordered by recency."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    older = _make_memory(
        session,
        event.user_id,
        "较旧的记忆",
        approved_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    newer = _make_memory(
        session,
        event.user_id,
        "较新的记忆",
        approved_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    session.commit()

    section, ids = build_memory_section(
        session, event.user_id, query="完全不相干的一句话"
    )

    assert ids == [newer.id, older.id]


def test_query_ranking_still_respects_the_budget(alembic_runner, session):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    relevant = _make_memory(
        session, event.user_id, "外婆爱吃桂花糕" + "甜" * 60
    )
    _make_memory(session, event.user_id, "无关记忆" + "丙" * 60)
    session.commit()

    budget = len(_MEMORY_HEADER) + len("外婆爱吃桂花糕" + "甜" * 60) + 10
    section, ids = build_memory_section(
        session, event.user_id, budget=budget, query="给外婆买桂花糕"
    )

    assert ids == [relevant.id]
    assert len(section) <= budget


def test_vector_ranking_finds_a_memory_with_no_shared_words(
    alembic_runner, session, monkeypatch
):
    """The point of embeddings: 「想吃点心」 matches 「爱吃桂花糕」."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    semantic = _make_memory(session, event.user_id, "外婆爱吃桂花糕")
    lexical = _make_memory(
        session,
        event.user_id,
        "点心店的老板姓王",
        approved_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    session.commit()

    from app import embeddings

    vectors = {
        "她想吃点心": [1.0, 0.0],
        "外婆爱吃桂花糕": [0.9, 0.1],
        "点心店的老板姓王": [0.0, 1.0],
    }
    monkeypatch.setattr(embeddings, "is_enabled", lambda: True)
    monkeypatch.setattr(embeddings, "current_model", lambda: "fake-model")
    monkeypatch.setattr(
        embeddings, "embed", lambda texts: [vectors[t] for t in texts]
    )

    section, ids = build_memory_section(
        session, event.user_id, query="她想吃点心"
    )

    assert ids == [semantic.id, lexical.id]


def test_vector_ranking_falls_back_to_lexical_when_the_service_fails(
    alembic_runner, session, monkeypatch
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    relevant = _make_memory(
        session,
        event.user_id,
        "外婆爱吃桂花糕",
        approved_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    newer = _make_memory(
        session,
        event.user_id,
        "外婆每天早起走路",
        approved_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    session.commit()

    from app import embeddings

    monkeypatch.setattr(embeddings, "is_enabled", lambda: True)
    monkeypatch.setattr(embeddings, "current_model", lambda: "fake-model")
    monkeypatch.setattr(embeddings, "embed", lambda texts: None)

    section, ids = build_memory_section(
        session, event.user_id, query="桂花糕"
    )

    # Lexical ranking still puts the桂花糕 memory first; nothing raised.
    assert ids == [relevant.id, newer.id]


def test_memory_embeddings_are_stored_once(alembic_runner, session, monkeypatch):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    _make_memory(session, event.user_id, "外婆爱吃桂花糕")
    session.commit()

    from app import embeddings

    embedded: list[str] = []

    def fake_embed(texts):
        embedded.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embeddings, "is_enabled", lambda: True)
    monkeypatch.setattr(embeddings, "current_model", lambda: "fake-model")
    monkeypatch.setattr(embeddings, "embed", fake_embed)

    build_memory_section(session, event.user_id, query="点心")
    first = list(embedded)
    build_memory_section(session, event.user_id, query="点心")

    # The memory is embedded once and reused; only the query is embedded again.
    assert first.count("外婆爱吃桂花糕") == 1
    assert embedded.count("外婆爱吃桂花糕") == 1


def test_invalid_model_output_is_permanent(alembic_runner, session, monkeypatch):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    session.commit()

    def not_a_list(system, user, **kwargs):
        return model_gateway.ModelResult(
            content="I cannot do that.",
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
        )

    monkeypatch.setattr(model_gateway, "generate", not_a_list)

    with pytest.raises(model_gateway.PermanentTaskError) as exc:
        orchestrator.run(session, task)
    assert getattr(exc.value, "retryable", True) is False


def test_empty_candidate_list_is_permanent(alembic_runner, session, monkeypatch):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    session.commit()

    monkeypatch.setattr(
        model_gateway, "generate", lambda system, user, **kw: _result([])
    )

    with pytest.raises(model_gateway.PermanentTaskError):
        orchestrator.run(session, task)


# --------------------------------------------------------------------------
# feedback
# --------------------------------------------------------------------------


def test_feedback_records_edit_content(client, candidate):
    from app.db import SessionLocal

    response = client.post(
        "/api/feedback",
        json={
            "user_id": candidate.user_id,
            "candidate_id": candidate.id,
            "action": "edited",
            "final_content": "改过的",
        },
    )
    assert response.status_code in (200, 201)

    with SessionLocal() as session:
        row = session.execute(select(ReplyFeedback)).scalars().one()
    assert row.candidate_id == candidate.id
    assert row.event_id == candidate.event_id
    assert row.action == "edited"
    assert row.final_content == "改过的"


@pytest.mark.parametrize("payload_missing", [True, False])
def test_edited_feedback_requires_final_content(client, candidate, payload_missing):
    body = {
        "user_id": candidate.user_id,
        "candidate_id": candidate.id,
        "action": "edited",
    }
    if not payload_missing:
        body["final_content"] = "   "

    response = client.post("/api/feedback", json=body)
    assert response.status_code == 422

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(select(ReplyFeedback)).first() is None


def test_feedback_unknown_candidate_is_rejected(client):
    response = client.post(
        "/api/feedback",
        json={"user_id": 1, "candidate_id": 999999, "action": "accepted"},
    )
    assert response.status_code == 404

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(select(ReplyFeedback)).first() is None


def test_feedback_other_action_rejects_unknown_candidate(client):
    for action in ("accepted", "rejected", "regenerated"):
        response = client.post(
            "/api/feedback",
            json={"user_id": 1, "candidate_id": 424242, "action": action},
        )
        assert response.status_code == 404


def test_feedback_event_mismatch_is_rejected(client, candidate, other_event):
    response = client.post(
        "/api/feedback",
        json={
            "user_id": candidate.user_id,
            "candidate_id": candidate.id,
            "event_id": other_event.id,
            "action": "accepted",
        },
    )
    assert response.status_code == 422

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(select(ReplyFeedback)).first() is None


def test_feedback_accepts_matching_event_id(client, candidate):
    response = client.post(
        "/api/feedback",
        json={
            "user_id": candidate.user_id,
            "candidate_id": candidate.id,
            "event_id": candidate.event_id,
            "action": "accepted",
        },
    )
    assert response.status_code in (200, 201)


def test_feedback_rejects_invalid_action(client, candidate):
    response = client.post(
        "/api/feedback",
        json={
            "user_id": candidate.user_id,
            "candidate_id": candidate.id,
            "action": "liked",
        },
    )
    assert response.status_code == 422


def _row_counts(session) -> dict[str, int]:
    tables = [
        name
        for name in inspect(session.bind).get_table_names()
        if name != "alembic_version"
    ]
    return {
        name: session.execute(
            text(f'SELECT count(*) FROM "{name}"')
        ).scalar_one()
        for name in tables
    }


def test_feedback_enqueues_proposal_but_creates_no_memory(client, session, candidate):
    """Feedback records the action and enqueues a proposal only when accepted.

    Two branches, one rule: a model call is spent only for feedback that
    signals a reply worth learning from.

    * ``accepted`` records the feedback row and enqueues one ``memory_proposal``
      task (plus its outbox row) — the invariant widened when the proposal
      trigger was connected in the gap task;
    * ``rejected`` records the feedback row and enqueues **nothing**: the user
      declined the reply, so no proposal task and no model call are spent on
      it.

    In both branches no ``memory*`` table grows — the workflow only proposes,
    and human approval is the only writer of ``memories``.
    """
    def post(action, **extra):
        return client.post(
            "/api/feedback",
            json={
                "user_id": candidate.user_id,
                "candidate_id": candidate.id,
                "action": action,
                **extra,
            },
        )

    # Branch 1 — accepted: help + one task + one outbox row.
    before = _row_counts(session)
    assert post("accepted").status_code in (200, 201)
    session.expire_all()
    after_accept = _row_counts(session)
    grown = {
        name: after_accept[name] - before.get(name, 0)
        for name in after_accept
        if after_accept[name] != before.get(name, 0)
    }
    assert grown == {"reply_feedback": 1, "tasks": 1, "outbox": 1}

    # Branch 2 — rejected: feedback only, no task and no outbox row.
    before_reject = _row_counts(session)
    assert post("rejected").status_code in (200, 201)
    session.expire_all()
    after_reject = _row_counts(session)
    grown_reject = {
        name: after_reject[name] - before_reject.get(name, 0)
        for name in after_reject
        if after_reject[name] != before_reject.get(name, 0)
    }
    assert grown_reject == {"reply_feedback": 1}

    # Guard for the memory stage: recording feedback may not create a proposal
    # or a memory on its own.
    for name, count in after_reject.items():
        if "memor" in name:
            assert count == 0
