"""Task 9: memory proposals and human review.

Contract requirements pinned by the brief:

1. **A rejected proposal may be proposed again.** The dedupe index is
   *partial* — ``UNIQUE (user_id, md5(content)) WHERE status = 'pending'``.
   Two pending identical proposals collide; a rejected one never blocks a
   new pending one. Both directions are tested here.
2. **Approval is one transaction.** The ``memories`` row is inserted and the
   proposal flips to ``approved`` together, so a half-applied review (memory
   created, proposal still pending) is impossible. A test forces the memory
   write to fail and asserts the proposal is still ``pending``.
3. **V1 never creates a memory automatically.** The workflow writes
   ``memory_proposals`` only; after a workflow run ``memories`` is empty.
4. **Evidence must belong to the proposal's user.** ``source_event_ids`` are
   validated against ownership both when the workflow stores a proposal and
   when the review endpoint approves one.
5. **A proposal is reviewed at most once.** Approving (or rejecting) an
   already-reviewed proposal is ``409``, not a silent second application.
6. **Every query is user-scoped.** The list endpoint requires ``user_id`` and
   never returns another user's proposals; the review endpoint refuses a
   proposal owned by someone else with ``404``.

V1 has no auth header. ``user_id`` is therefore supplied explicitly and is
**required on both endpoints**; a proposal owned by someone else is ``404``.

The brief's sketch calls ``make_proposal("爱吃甜", status=...)``; here the
helper also takes the owning user because ``user_id`` is mandatory.
"""

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app import model_gateway
from app.models.event import Event
from app.models.memory import Memory
from app.models.memory_proposal import MemoryProposal
from app.models.reply_candidate import ReplyCandidate
from app.models.reply_feedback import ReplyFeedback
from app.models.source import DataSource
from app.models.task import Task
from app.models.user import User
from app.super_agent import orchestrator
from app.super_agent.workflows.propose_memory import build_user_prompt
from app.tasks import create, idempotency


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


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}@example.com"


def _seed_user(session, prefix: str = "mem") -> User:
    user = User(email=_email(prefix))
    session.add(user)
    session.flush()
    return user


def _seed_event(
    session, user: User, *, content: str = "明天下午三点能见面吗？", deleted=False
) -> Event:
    source = DataSource(user_id=user.id, kind="generic_text", label="test")
    session.add(source)
    session.flush()
    event = Event(
        user_id=user.id,
        source_id=source.id,
        external_id=None,
        happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
        sender="张三",
        content=content,
        status="ready",
        deleted_at=datetime.now(timezone.utc) if deleted else None,
    )
    session.add(event)
    session.flush()
    return event


def _seed_user_with_event(session, prefix: str = "mem", **event_kwargs):
    user = _seed_user(session, prefix)
    event = _seed_event(session, user, **event_kwargs)
    return user, event


def _seed_feedback(
    session, event: Event, *, action: str = "edited", final_content: str | None = "好的，明天见"
) -> ReplyFeedback:
    feedback = ReplyFeedback(
        candidate_id=None,
        event_id=event.id,
        action=action,
        final_content=final_content,
    )
    session.add(feedback)
    session.flush()
    return feedback


def make_proposal(
    session,
    user: User,
    content: str = "爱吃甜",
    *,
    status: str = "pending",
    source_event_ids: list[int] | None = None,
) -> MemoryProposal:
    """Insert one proposal row; ``flush`` surfaces a unique-index conflict."""
    proposal = MemoryProposal(
        user_id=user.id,
        content=content,
        source_event_ids=[] if source_event_ids is None else source_event_ids,
        status=status,
    )
    session.add(proposal)
    session.flush()
    return proposal


def _make_task(session, feedback: ReplyFeedback, version: str = "ext-v1") -> Task:
    return create.create_task(
        session,
        "memory_proposal",
        idempotency.memory_proposal(feedback.id, version),
        {"feedback_id": feedback.id, "extractor_version": version},
    )


def _result(payload, *, provider="fake-provider", model="fake-model"):
    return model_gateway.ModelResult(
        content=json.dumps(payload),
        provider=provider,
        model=model,
        input_tokens=13,
        output_tokens=7,
    )


@pytest.fixture
def fake_gateway(monkeypatch):
    """The model proposes one memory and cites no extra events."""
    calls = []

    def fake(system: str, user: str, **kwargs):
        calls.append((system, user))
        return _result({"memory": "用户爱吃甜食", "source_event_ids": []})

    monkeypatch.setattr(model_gateway, "generate", fake)
    return calls


def _memory_count(session) -> int:
    return session.execute(select(func.count()).select_from(Memory)).scalar_one()


def _review(client, proposal_id: int, action: str, user_id: int | None = None):
    body: dict[str, object] = {"action": action}
    if user_id is not None:
        body["user_id"] = user_id
    return client.post(f"/api/memories/proposals/{proposal_id}/review", json=body)


@pytest.fixture
def seeded(client):
    """One user + live event + pending proposal, committed and API-visible."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        user, event = _seed_user_with_event(session, "seed")
        proposal = make_proposal(
            session, user, content="爱吃甜", source_event_ids=[event.id]
        )
        session.commit()
        return SimpleNamespace(
            user_id=user.id,
            event_id=event.id,
            proposal_id=proposal.id,
            content="爱吃甜",
        )


@pytest.fixture
def two_users(client):
    """Two independent users, each with one event and one pending proposal."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        a, a_event = _seed_user_with_event(session, "user-a")
        b, b_event = _seed_user_with_event(session, "user-b")
        a_proposals = [
            make_proposal(session, a, content="A 的爱好", source_event_ids=[a_event.id]),
            make_proposal(session, a, content="A 的地铁站", source_event_ids=[a_event.id]),
        ]
        make_proposal(session, a, content="A 的旧记忆", status="rejected")
        b_proposal = make_proposal(
            session, b, content="B 的爱好", source_event_ids=[b_event.id]
        )
        session.commit()
        return SimpleNamespace(
            a_id=a.id,
            b_id=b.id,
            a_event_id=a_event.id,
            b_event_id=b_event.id,
            a_proposal_ids=[p.id for p in a_proposals],
            b_proposal_id=b_proposal.id,
        )


# --------------------------------------------------------------------------
# schema: the partial unique index (rule 1)
# --------------------------------------------------------------------------


def test_rejected_proposal_can_be_proposed_again(alembic_runner, session):
    """A rejected row on the same content must not block a new pending one."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)

    p1 = make_proposal(session, user, "爱吃甜", status="rejected")
    p2 = make_proposal(session, user, "爱吃甜", status="pending")

    assert p2.id != p1.id
    session.commit()
    assert session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one() == 2


def test_two_pending_identical_proposals_conflict(alembic_runner, session):
    """The index still prevents a second *pending* row with the same content."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    make_proposal(session, user, "爱吃甜", status="pending")

    with pytest.raises(IntegrityError):
        make_proposal(session, user, "爱吃甜", status="pending")
    session.rollback()


def test_identical_content_is_independent_per_user(alembic_runner, session):
    """``user_id`` is part of the key: the same words may be pending for two users."""
    alembic_runner.upgrade("head")
    user_a = _seed_user(session, "a")
    user_b = _seed_user(session, "b")

    make_proposal(session, user_a, "爱吃甜", status="pending")
    make_proposal(session, user_b, "爱吃甜", status="pending")
    session.commit()

    assert session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one() == 2


def test_partial_unique_index_definition(alembic_runner):
    """The index must be unique, keyed on md5(content) and pending-only."""
    alembic_runner.upgrade("head")
    from app.db import engine

    with engine.connect() as conn:
        indexdef = conn.execute(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() "
                "AND tablename = 'memory_proposals' "
                "AND indexname = 'uq_memory_pending'"
            )
        ).scalar_one()

    assert "UNIQUE INDEX" in indexdef
    assert "user_id" in indexdef
    assert "md5(content)" in indexdef
    assert "WHERE (status = 'pending'::text)" in indexdef


def test_both_tables_have_created_at(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    inspector = inspect(engine)
    for table in ("memory_proposals", "memories"):
        columns = {column["name"] for column in inspector.get_columns(table)}
        assert "created_at" in columns, table


def test_status_check_rejects_unknown_values(alembic_runner, session):
    """A bogus status would be a ghost row: invisible to lists, unreviewable."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)

    with pytest.raises(IntegrityError):
        make_proposal(session, user, "幽灵行", status="bogus")
    session.rollback()


def test_status_check_constraint_definition(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    with engine.connect() as conn:
        definition = conn.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conname = 'ck_memory_proposals_status'"
            )
        ).scalar_one()

    assert "pending" in definition
    assert "approved" in definition
    assert "rejected" in definition


def test_migration_round_trip(alembic_runner):
    """0005 upgrades, downgrades to 0004 and re-upgrades cleanly."""
    from app.db import engine

    alembic_runner.upgrade("head")
    assert {"memory_proposals", "memories"} <= set(
        inspect(engine).get_table_names()
    )

    alembic_runner.downgrade("0004")
    remaining = set(inspect(engine).get_table_names())
    assert "memory_proposals" not in remaining
    assert "memories" not in remaining

    alembic_runner.upgrade("head")
    assert {"memory_proposals", "memories"} <= set(
        inspect(engine).get_table_names()
    )


# --------------------------------------------------------------------------
# the workflow (rule 3): proposals, never memories
# --------------------------------------------------------------------------


def test_workflow_creates_a_proposal_and_no_memory(
    alembic_runner, session, fake_gateway
):
    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    outcome = orchestrator.run(session, task)
    session.commit()

    proposals = session.execute(select(MemoryProposal)).scalars().all()
    assert len(proposals) == 1
    proposal = proposals[0]
    assert proposal.status == "pending"
    assert proposal.user_id == user.id
    assert proposal.content == "用户爱吃甜食"
    assert proposal.source_event_ids == [event.id]
    assert _memory_count(session) == 0

    assert outcome.task_type == "memory_proposal"
    assert outcome.result_ref == f"memory_proposals:{feedback.id}:ext-v1"
    assert outcome.details.proposal_ids == [proposal.id]
    assert outcome.details.skipped == 0


def test_workflow_never_creates_a_memory_even_with_many_proposals(
    alembic_runner, session, fake_gateway
):
    """The only writer of ``memories`` is the review endpoint."""
    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    for index in range(3):
        feedback = _seed_feedback(session, event)
        _make_task(session, feedback, version=f"ext-{index}")
    session.commit()

    for task in session.execute(select(Task)).scalars().all():
        orchestrator.run(session, task)
    session.commit()

    # Identical content + same user: the pending partial index keeps one.
    assert session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one() == 1
    assert _memory_count(session) == 0


def test_workflow_null_memory_stores_nothing(alembic_runner, session, monkeypatch):
    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    monkeypatch.setattr(
        model_gateway, "generate", lambda system, user, **kw: _result({"memory": None})
    )

    outcome = orchestrator.run(session, task)
    session.commit()

    assert session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one() == 0
    assert _memory_count(session) == 0
    assert outcome.details.proposal_ids == []


# --------------------------------------------------------------------------
# the trigger wired in the gap task: feedback → task → worker → proposal
# --------------------------------------------------------------------------


def _post_feedback_for_candidate(client, *, action: str = "accepted"):
    """Seed a user/event/candidate, then POST feedback; return their ids."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        user, event = _seed_user_with_event(session, "chain")
        candidate = ReplyCandidate(
            event_id=event.id,
            request_id=uuid.uuid4().hex,
            content="好的，明天下午三点见。",
            provider="fake-provider",
            model="fake-model",
        )
        session.add(candidate)
        session.commit()
        user_id = user.id
        event_id = event.id
        candidate_id = candidate.id

    response = client.post(
        "/api/feedback",
        json={
            "user_id": user_id,
            "candidate_id": candidate_id,
            "action": action,
        },
    )
    assert response.status_code == 201
    return SimpleNamespace(
        user_id=user_id, event_id=event_id, candidate_id=candidate_id
    )


def test_empty_model_answer_means_nothing_to_remember(
    alembic_runner, session, monkeypatch
):
    """An empty answer is not a failure here.

    Observed on a real model: when there is nothing worth remembering it
    sometimes returns no content at all instead of ``{"memory": null}``. Empty
    is retryable at the gateway, so treating it as an error burned three calls
    and left a failed task for a perfectly ordinary message.
    """
    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    def empty(system, user, **kwargs):
        raise model_gateway.EmptyCompletion("empty content")

    monkeypatch.setattr(model_gateway, "generate", empty)

    outcome = orchestrator.run(session, task)
    session.commit()

    assert outcome.details.proposal_ids == []
    assert (
        session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one()
        == 0
    )


def test_feedback_post_runs_the_whole_proposal_chain(client, fake_gateway):
    """E2E: feedback enqueues a proposal task; a worker run stores a proposal.

    ``memories`` stays empty — the workflow may only propose, and approval is
    the only way a memory is created.
    """
    from app import worker
    from app.db import SessionLocal

    ids = _post_feedback_for_candidate(client)

    with SessionLocal() as session:
        tasks = session.execute(select(Task)).scalars().all()
        assert len(tasks) == 1
        assert tasks[0].task_type == "memory_proposal"
        assert tasks[0].idempotency_key.startswith("memory-proposal:")

    # The worker claims the enqueued task and runs the proposal workflow.
    with SessionLocal() as session:
        assert worker.process_one(session, "w-chain") is True

    with SessionLocal() as session:
        proposals = session.execute(select(MemoryProposal)).scalars().all()
        assert len(proposals) == 1
        assert proposals[0].status == "pending"
        assert proposals[0].user_id == ids.user_id
        assert proposals[0].source_event_ids == [ids.event_id]
        assert _memory_count(session) == 0


def test_duplicate_delivery_does_not_duplicate_task_or_proposal(
    client, fake_gateway
):
    """A second delivery of the same task re-runs it without side effects.

    The task row is requeued (as a crashed worker's redelivery would be) and
    claimed again. The proposal's ``ON CONFLICT DO NOTHING`` against the
    pending partial index must keep exactly one proposal and one task.
    """
    from app import worker
    from app.db import SessionLocal

    _post_feedback_for_candidate(client)

    with SessionLocal() as session:
        assert worker.process_one(session, "w-chain") is True

    with SessionLocal() as session:
        task = session.execute(select(Task)).scalar_one()
        task.status = "queued"
        task.worker_id = None
        task.lease_until = None
        task.finished_at = None
        session.commit()

    with SessionLocal() as session:
        assert worker.process_one(session, "w-chain-2") is True

    with SessionLocal() as session:
        assert session.execute(select(func.count()).select_from(Task)).scalar_one() == 1
        assert (
            session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one()
            == 1
        )
        assert _memory_count(session) == 0


def test_workflow_drops_source_events_of_another_user(
    alembic_runner, session, monkeypatch
):
    """Ownership is validated; foreign or unknown ids never reach the row."""
    alembic_runner.upgrade("head")
    owner, owned_event = _seed_user_with_event(session, "owner")
    _other, foreign_event = _seed_user_with_event(session, "other")
    feedback = _seed_feedback(session, owned_event)
    task = _make_task(session, feedback)
    session.commit()

    monkeypatch.setattr(
        model_gateway,
        "generate",
        lambda system, user, **kw: _result(
            {
                "memory": "用户周末喜欢爬山",
                "source_event_ids": [owned_event.id, foreign_event.id, 999999],
            }
        ),
    )

    orchestrator.run(session, task)
    session.commit()

    proposal = session.execute(select(MemoryProposal)).scalars().one()
    assert proposal.source_event_ids == [owned_event.id]


def test_workflow_drops_soft_deleted_source_events(
    alembic_runner, session, monkeypatch
):
    """A deleted event is not evidence: the memory must not outlive it."""
    alembic_runner.upgrade("head")
    owner, live_event = _seed_user_with_event(session, "owner")
    deleted_event = _seed_event(session, owner, deleted=True)
    feedback = _seed_feedback(session, live_event)
    task = _make_task(session, feedback)
    session.commit()

    monkeypatch.setattr(
        model_gateway,
        "generate",
        lambda system, user, **kw: _result(
            {"memory": "用户周末喜欢爬山", "source_event_ids": [deleted_event.id]}
        ),
    )

    orchestrator.run(session, task)
    session.commit()

    proposal = session.execute(select(MemoryProposal)).scalars().one()
    assert proposal.source_event_ids == [live_event.id]


def test_workflow_dedupes_an_identical_pending_proposal(
    alembic_runner, session, fake_gateway
):
    """Two feedbacks producing the same pending content store one row."""
    alembic_runner.upgrade("head")
    _user, event = _seed_user_with_event(session)
    first = _seed_feedback(session, event)
    second = _seed_feedback(session, event, action="accepted", final_content=None)
    task_one = _make_task(session, first, "ext-1")
    task_two = _make_task(session, second, "ext-1")
    session.commit()

    orchestrator.run(session, task_one)
    second_outcome = orchestrator.run(session, task_two)
    session.commit()

    assert session.execute(select(func.count()).select_from(MemoryProposal)).scalar_one() == 1
    assert second_outcome.details.proposal_ids == []
    assert second_outcome.details.skipped == 1


def test_workflow_prompt_carries_message_and_user_reply(
    alembic_runner, session, fake_gateway
):
    alembic_runner.upgrade("head")
    _user, event = _seed_user_with_event(session, content="周五之前把方案发我")
    feedback = _seed_feedback(session, event, action="edited", final_content="好，周五前发")
    task = _make_task(session, feedback)
    session.commit()

    orchestrator.run(session, task)

    system, user_prompt = fake_gateway[0]
    assert "json" in system.lower()
    assert "周五之前把方案发我" in user_prompt
    assert "好，周五前发" in user_prompt
    assert "edited" in user_prompt


def test_prompt_without_final_content_has_no_placeholder(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    _user, event = _seed_user_with_event(session, content="内容")
    feedback = _seed_feedback(session, event, action="accepted", final_content=None)
    session.flush()

    prompt = build_user_prompt(feedback, event)

    assert "final_reply:" not in prompt
    assert "None" not in prompt


def test_workflow_unknown_feedback_is_permanent(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(
        session,
        "memory_proposal",
        idempotency.memory_proposal(999999, "ext-v1"),
        {"feedback_id": 999999, "extractor_version": "ext-v1"},
    )
    session.commit()

    with pytest.raises(model_gateway.PermanentTaskError) as exc:
        orchestrator.run(session, task)
    assert getattr(exc.value, "retryable", True) is False


@pytest.mark.parametrize(
    "payload",
    [
        "not json at all",
        json.dumps(["not", "an", "object"]),
        json.dumps({"memory": 42}),
        json.dumps({"memory": "ok", "source_event_ids": "not-a-list"}),
        json.dumps({"memory": "ok", "source_event_ids": ["nope"]}),
    ],
)
def test_malformed_model_output_is_permanent(
    alembic_runner, session, monkeypatch, payload
):
    alembic_runner.upgrade("head")
    _user, event = _seed_user_with_event(session)
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    monkeypatch.setattr(
        model_gateway,
        "generate",
        lambda system, user, **kw: model_gateway.ModelResult(
            content=payload,
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
        ),
    )

    with pytest.raises(model_gateway.PermanentTaskError):
        orchestrator.run(session, task)
    session.rollback()


# --------------------------------------------------------------------------
# review: approval (rule 2) and one-shot semantics (rule 5)
# --------------------------------------------------------------------------


def test_approval_creates_memory_and_marks_proposal(client, seeded):
    response = _review(client, seeded.proposal_id, "approve", seeded.user_id)
    assert response.status_code == 200, response.text

    body = response.json()
    assert body["status"] == "approved"
    assert body["proposal_id"] == seeded.proposal_id
    assert body["memory_id"] is not None
    assert body["reviewed_at"] is not None

    from app.db import SessionLocal

    with SessionLocal() as session:
        proposal = session.get(MemoryProposal, seeded.proposal_id)
        assert proposal.status == "approved"
        assert proposal.reviewed_at is not None

        memories = session.execute(select(Memory)).scalars().all()
        assert len(memories) == 1
        memory = memories[0]
        assert memory.id == body["memory_id"]
        assert memory.user_id == seeded.user_id
        assert memory.proposal_id == seeded.proposal_id
        assert memory.content == seeded.content
        assert memory.source_event_ids == [seeded.event_id]
        assert memory.approved_at is not None
        assert memory.created_at is not None
        assert memory.archived_at is None


def test_approving_twice_creates_one_memory_and_conflicts(client, seeded):
    first = _review(client, seeded.proposal_id, "approve", seeded.user_id)
    assert first.status_code == 200

    second = _review(client, seeded.proposal_id, "approve", seeded.user_id)
    assert second.status_code == 409

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert _memory_count(session) == 1


def test_concurrent_approval_cas_rejects_the_stale_second_review(client, seeded):
    """The CAS branch — not the status pre-check — blocks the losing reviewer.

    A request session that already read the proposal as pending is kept open
    while another reviewer approves and commits. The endpoint then passes the
    pre-check on stale state and must lose the ``UPDATE ... WHERE status =
    'pending'`` compare-and-swap: 409, and still exactly one memory. Without
    this test the ``updated is None`` branch is never executed.
    """
    from fastapi.testclient import TestClient

    from app.db import SessionLocal, get_session
    from app.main import create_app

    stale = SessionLocal()
    try:
        loaded = stale.get(MemoryProposal, seeded.proposal_id)
        assert loaded.status == "pending"

        # Another reviewer approves the row and commits.
        first = _review(client, seeded.proposal_id, "approve", seeded.user_id)
        assert first.status_code == 200

        app = create_app()
        app.dependency_overrides[get_session] = lambda: stale
        with TestClient(app) as second_client:
            response = second_client.post(
                f"/api/memories/proposals/{seeded.proposal_id}/review",
                json={"action": "approve", "user_id": seeded.user_id},
            )
        app.dependency_overrides.clear()
    finally:
        stale.rollback()
        stale.close()

    assert response.status_code == 409
    assert "concurrently" in response.json()["detail"]

    with SessionLocal() as session:
        assert session.get(MemoryProposal, seeded.proposal_id).status == "approved"
        assert _memory_count(session) == 1


def test_rejection_creates_no_memory_and_cannot_then_be_approved(client, seeded):
    rejected = _review(client, seeded.proposal_id, "reject", seeded.user_id)
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["memory_id"] is None

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert _memory_count(session) == 0

    retry = _review(client, seeded.proposal_id, "approve", seeded.user_id)
    assert retry.status_code == 409

    with SessionLocal() as session:
        assert _memory_count(session) == 0
        assert session.get(MemoryProposal, seeded.proposal_id).status == "rejected"


def test_rejecting_twice_conflicts(client, seeded):
    assert _review(client, seeded.proposal_id, "reject", seeded.user_id).status_code == 200
    assert _review(client, seeded.proposal_id, "reject", seeded.user_id).status_code == 409


def test_review_accepts_status_spelling_aliases(client, seeded):
    """``approved``/``rejected`` are accepted as aliases of approve/reject."""
    response = _review(client, seeded.proposal_id, "approved", seeded.user_id)
    assert response.status_code == 200
    assert response.json()["status"] == "approved"


def test_review_unknown_proposal_is_404(client):
    assert _review(client, 999999, "approve", 1).status_code == 404


def test_review_invalid_action_is_422(client, seeded):
    response = client.post(
        f"/api/memories/proposals/{seeded.proposal_id}/review",
        json={"action": "archive", "user_id": seeded.user_id},
    )
    assert response.status_code == 422


def test_review_missing_action_is_422(client, seeded):
    response = client.post(
        f"/api/memories/proposals/{seeded.proposal_id}/review",
        json={"user_id": seeded.user_id},
    )
    assert response.status_code == 422


def test_review_other_users_proposal_is_404(client, two_users):
    """The explicit user must own the proposal; otherwise it is invisible."""
    response = _review(client, two_users.a_proposal_ids[0], "approve", two_users.b_id)
    assert response.status_code == 404

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.get(MemoryProposal, two_users.a_proposal_ids[0]).status == "pending"
        assert _memory_count(session) == 0


def test_review_requires_user_id(client, seeded):
    """Like the list endpoint, review refuses to operate without a user scope."""
    response = client.post(
        f"/api/memories/proposals/{seeded.proposal_id}/review",
        json={"action": "approve"},
    )
    assert response.status_code == 422

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.get(MemoryProposal, seeded.proposal_id).status == "pending"
        assert _memory_count(session) == 0


# --------------------------------------------------------------------------
# review: evidence ownership (rule 4)
# --------------------------------------------------------------------------


def test_foreign_source_event_cannot_be_approved(client):
    """A proposal citing another user's event is rejected, never approved."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        owner, _owned_event = _seed_user_with_event(session, "owner")
        _other, foreign_event = _seed_user_with_event(session, "other")
        proposal = make_proposal(
            session,
            owner,
            content="跨用户的证据",
            source_event_ids=[foreign_event.id],
        )
        session.commit()
        owner_id, proposal_id = owner.id, proposal.id

    response = _review(client, proposal_id, "approve", owner_id)
    assert response.status_code == 422

    with SessionLocal() as session:
        assert session.get(MemoryProposal, proposal_id).status == "pending"
        assert _memory_count(session) == 0


def test_unknown_source_event_cannot_be_approved(client):
    from app.db import SessionLocal

    with SessionLocal() as session:
        owner, _owned_event = _seed_user_with_event(session, "owner")
        proposal = make_proposal(
            session, owner, content="证据不存在", source_event_ids=[999999]
        )
        session.commit()
        owner_id, proposal_id = owner.id, proposal.id

    assert _review(client, proposal_id, "approve", owner_id).status_code == 422

    with SessionLocal() as session:
        assert session.get(MemoryProposal, proposal_id).status == "pending"
        assert _memory_count(session) == 0


def test_soft_deleted_source_event_cannot_be_approved(client):
    from app.db import SessionLocal

    with SessionLocal() as session:
        owner, _live_event = _seed_user_with_event(session, "owner")
        deleted_event = _seed_event(session, owner, deleted=True)
        proposal = make_proposal(
            session,
            owner,
            content="基于已删除事件",
            source_event_ids=[deleted_event.id],
        )
        session.commit()
        owner_id, proposal_id = owner.id, proposal.id

    response = _review(client, proposal_id, "approve", owner_id)
    assert response.status_code == 422

    with SessionLocal() as session:
        assert session.get(MemoryProposal, proposal_id).status == "pending"
        assert _memory_count(session) == 0


def test_reject_ignores_unowned_source_events(client):
    """Rejecting writes no memory, so evidence ownership is not a gate there."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        owner, _owned_event = _seed_user_with_event(session, "owner")
        _other, foreign_event = _seed_user_with_event(session, "other")
        proposal = make_proposal(
            session, owner, content="有问题的证据", source_event_ids=[foreign_event.id]
        )
        session.commit()
        owner_id, proposal_id = owner.id, proposal.id

    response = _review(client, proposal_id, "reject", owner_id)
    assert response.status_code == 200
    assert response.json()["status"] == "rejected"


# --------------------------------------------------------------------------
# atomicity (rule 2): a failed memory write leaves the proposal pending
# --------------------------------------------------------------------------


def test_approval_rolls_back_when_the_memory_write_fails(
    client, seeded, monkeypatch
):
    """Status flip and memory insert share one transaction; no half state."""
    import app.api.memories as memories_api

    class ExplodingMemory:
        def __init__(self, **kwargs):
            raise RuntimeError("simulated memory write failure")

    monkeypatch.setattr(memories_api, "Memory", ExplodingMemory)

    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(), raise_server_exceptions=False) as failing_client:
        response = failing_client.post(
            f"/api/memories/proposals/{seeded.proposal_id}/review",
            json={"action": "approve", "user_id": seeded.user_id},
        )
    assert response.status_code == 500

    from app.db import SessionLocal

    with SessionLocal() as session:
        proposal = session.get(MemoryProposal, seeded.proposal_id)
        assert proposal.status == "pending"
        assert proposal.reviewed_at is None
        assert _memory_count(session) == 0


# --------------------------------------------------------------------------
# listing (rule 6): pending only, user-scoped
# --------------------------------------------------------------------------


def test_list_pending_proposals_is_user_scoped(client, two_users):
    response = client.get(
        "/api/memories/proposals", params={"user_id": two_users.a_id}
    )
    assert response.status_code == 200

    body = response.json()
    assert [item["id"] for item in body] == two_users.a_proposal_ids
    assert all(item["status"] == "pending" for item in body)
    assert all(item["source_event_ids"] == [two_users.a_event_id] for item in body)
    assert all(item["created_at"] for item in body)

    other = client.get(
        "/api/memories/proposals", params={"user_id": two_users.b_id}
    ).json()
    assert [item["id"] for item in other] == [two_users.b_proposal_id]


def test_list_proposals_requires_user_id(client):
    """An unfiltered list is refused: every query is scoped to a user."""
    assert client.get("/api/memories/proposals").status_code == 422


def test_list_proposals_empty_for_unknown_user(client):
    response = client.get("/api/memories/proposals", params={"user_id": 999999})
    assert response.status_code == 200
    assert response.json() == []


def test_approved_proposals_leave_the_pending_list(client, seeded):
    assert len(client.get("/api/memories/proposals", params={"user_id": seeded.user_id}).json()) == 1
    _review(client, seeded.proposal_id, "approve", seeded.user_id)
    assert client.get("/api/memories/proposals", params={"user_id": seeded.user_id}).json() == []


# --------------------------------------------------------------------------
# the full re-proposal lifecycle (rule 1 end to end)
# --------------------------------------------------------------------------


def test_rejected_content_can_be_proposed_again_and_then_approved(client):
    from app.db import SessionLocal

    with SessionLocal() as session:
        user, event = _seed_user_with_event(session, "lifecycle")
        first = make_proposal(
            session, user, "爱吃甜", source_event_ids=[event.id]
        )
        session.commit()
        user_id, event_id, first_id = user.id, event.id, first.id

    rejected = _review(client, first_id, "reject", user_id)
    assert rejected.status_code == 200

    # The partial index lets the same content become pending again.
    with SessionLocal() as session:
        same_user = session.get(User, user_id)
        second = make_proposal(
            session, same_user, content="爱吃甜", source_event_ids=[event_id]
        )
        second_id = second.id
        session.commit()

    approved = _review(client, second_id, "approve", user_id)
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    with SessionLocal() as session:
        statuses = {
            row.id: row.status
            for row in session.execute(select(MemoryProposal)).scalars()
        }
        assert statuses == {first_id: "rejected", second_id: "approved"}
        assert _memory_count(session) == 1
        memory = session.execute(select(Memory)).scalars().one()
        assert memory.content == "爱吃甜"
        assert memory.source_event_ids == [event_id]


def test_workflow_can_propose_again_after_rejection(client, monkeypatch):
    """Rule 1 end to end: reject a workflow proposal, run the workflow again
    for a new feedback with the same content, then approve the new one."""
    from app.db import SessionLocal

    monkeypatch.setattr(
        model_gateway,
        "generate",
        lambda system, user, **kw: _result({"memory": "用户爱吃甜食"}),
    )

    with SessionLocal() as session:
        user, event = _seed_user_with_event(session, "workflow-reproposal")
        first_feedback = _seed_feedback(session, event)
        first_task = _make_task(session, first_feedback, "ext-1")
        session.commit()

        first_outcome = orchestrator.run(session, first_task)
        session.commit()
        first_id = first_outcome.details.proposal_ids[0]
        user_id = user.id
        event_id = event.id

    assert _review(client, first_id, "reject", user_id).status_code == 200

    with SessionLocal() as session:
        second_feedback = _seed_feedback(session, session.get(Event, event_id))
        second_task = _make_task(session, second_feedback, "ext-2")
        session.commit()

        second_outcome = orchestrator.run(session, second_task)
        session.commit()

        assert second_outcome.details.proposal_ids
        second_id = second_outcome.details.proposal_ids[0]
        assert second_id != first_id
        rows = session.execute(select(MemoryProposal)).scalars().all()
        assert {row.status for row in rows} == {"rejected", "pending"}
        assert {row.content for row in rows} == {"用户爱吃甜食"}

    assert _review(client, second_id, "approve", user_id).status_code == 200

    with SessionLocal() as session:
        assert _memory_count(session) == 1


def test_approved_memories_are_listed(client, session):
    """The console needs to show what the assistant actually remembers,
    not only what awaits review."""
    from datetime import datetime, timezone

    from app.models.memory import Memory
    from app.models.user import User

    user = User(email="mems-list@example.com")
    session.add(user)
    session.flush()
    session.add(
        Memory(
            user_id=user.id,
            content="阿明通常在周末回老家看外婆",
            source_event_ids=[],
            approved_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    body = client.get("/api/memories", params={"user_id": user.id}).json()

    assert [row["content"] for row in body] == ["阿明通常在周末回老家看外婆"]
    assert body[0]["id"] > 0


def test_an_empty_answer_is_retried_once_before_giving_up(
    alembic_runner, session, monkeypatch
):
    """Empty must not silently drop a real memory.

    A live run produced an empty answer for a message that did name a durable
    fact (a business trip). One retry recovers it; the workflow only treats
    empty as "nothing to remember" when the retry is empty too.
    """
    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    calls = {"n": 0}

    def flaky(system, user_prompt, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise model_gateway.EmptyCompletion("empty content")
        return _result({"memory": "阿明下周三去深圳出差三天", "source_event_ids": [event.id]})

    monkeypatch.setattr(model_gateway, "generate", flaky)

    outcome = orchestrator.run(session, task)
    session.commit()

    assert calls["n"] == 2
    proposals = session.execute(select(MemoryProposal)).scalars().all()
    assert [p.content for p in proposals] == ["阿明下周三去深圳出差三天"]
    assert outcome.details.proposal_ids == [proposals[0].id]


def test_workflow_proposal_keeps_the_events_contact(
    alembic_runner, session, fake_gateway
):
    """A fact learned in one person's conversation must not become global."""
    from app.models.contact import Contact

    alembic_runner.upgrade("head")
    user, event = _seed_user_with_event(session)
    contact = Contact(user_id=user.id, display_name="客户王", relation="client")
    session.add(contact)
    session.flush()
    event.contact_id = contact.id
    feedback = _seed_feedback(session, event)
    task = _make_task(session, feedback)
    session.commit()

    orchestrator.run(session, task)
    session.commit()

    proposal = session.execute(select(MemoryProposal)).scalars().one()
    assert proposal.contact_id == contact.id
