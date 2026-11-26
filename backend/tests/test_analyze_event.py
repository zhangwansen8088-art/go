"""Task 7: the event-analysis workflow and the type-dispatching orchestrator.

These tests pin the three contract requirements in the brief:

1. **Failure classification is data-driven.** The worker branches on
   ``getattr(exc, "retryable", True)`` / ``getattr(exc, "rate_limited",
   False)`` — never on exception class or ``except`` order. A permanent error
   must fail on the *first* attempt.
2. **A rate limit is not a task failure.** ``RateLimited`` must not call
   ``finish.fail``: the task goes back to ``retrying`` with
   ``rate_limited_until`` set and ``attempts`` untouched.
3. **Event status follows the state machine.** ``received`` → ``analyzing``
   at claim time, ``ready`` on success, ``analysis_failed`` only when the
   task reaches ``failed``. While a task is ``retrying`` the event must stay
   ``analyzing`` — checked through a real failure → retry → success cycle.

Plus the duplicate-delivery guarantee: two deliveries of the same task write
exactly one ``event_analysis`` row (``ON CONFLICT ... DO NOTHING``).
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app import model_gateway, worker
from app.models.event import Event
from app.models.event_analysis import EventAnalysis
from app.models.source import DataSource
from app.models.task import Task
from app.models.user import User
from app.super_agent import orchestrator
from app.super_agent.workflows import analyze_event
from app.tasks import claim, create, finish, idempotency

PIPELINE_VERSION = idempotency.PIPELINE_VERSION


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _past() -> datetime:
    # 60s: the test container's clock can lag the host by ~1s, so a one-second
    # margin can still be in the container's future and read as unexpired.
    return _now() - timedelta(seconds=60)


def _ok_result(summary="想约明天下午三点见面。", intent="约见面") -> model_gateway.ModelResult:
    return model_gateway.ModelResult(
        content=json.dumps({"summary": summary, "intent": intent}),
        provider="fake-provider",
        model="fake-model-1",
        input_tokens=17,
        output_tokens=9,
    )


def _make_event(session, *, status="received", sender="张三", content="明天下午三点能见面吗？"):
    user = User(email=f"user-{_now().timestamp()}@example.com")
    session.add(user)
    session.flush()
    source = DataSource(user_id=user.id, kind="wechat", label="test")
    session.add(source)
    session.flush()
    event = Event(
        user_id=user.id,
        source_id=source.id,
        external_id=None,
        happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
        sender=sender,
        content=content,
        status=status,
    )
    session.add(event)
    session.flush()
    return event


def _make_task(session, event, *, pipeline_version=PIPELINE_VERSION):
    return create.create_task(
        session,
        "event_analysis",
        idempotency.event_analysis(event.id, pipeline_version),
        {"event_id": event.id},
    )


def _fresh(session, model, pk):
    """Reload a row after a commit expired the instance."""
    session.expire_all()
    return session.get(model, pk)


def _release(session, task_id):
    """Make a retrying/rate-limited task claimable again immediately."""
    row = session.get(Task, task_id)
    row.lease_until = _past()
    if row.rate_limited_until is not None:
        row.rate_limited_until = _past()
    session.commit()


@pytest.fixture
def fake_gateway(monkeypatch):
    calls = []

    def fake(system: str, user: str, **kwargs):
        calls.append((system, user))
        return _ok_result()

    monkeypatch.setattr(model_gateway, "generate", fake)
    return calls


# --------------------------------------------------------------------------
# success path
# --------------------------------------------------------------------------


def test_analysis_sets_event_ready(alembic_runner, session, fake_gateway):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    session.commit()

    result = orchestrator.run(session, task)
    session.commit()

    assert _fresh(session, Event, event.id).status == "ready"
    analyses = session.execute(select(EventAnalysis)).scalars().all()
    assert len(analyses) == 1
    row = analyses[0]
    assert row.event_id == event.id
    assert row.task_id == task.id
    assert row.summary == "想约明天下午三点见面。"
    assert row.intent == "约见面"
    assert row.provider == "fake-provider"
    assert row.model == "fake-model-1"
    assert row.input_tokens == 17
    assert row.output_tokens == 9
    assert row.pipeline_version == PIPELINE_VERSION
    assert result.task_type == "event_analysis"
    assert result.result_ref


def test_the_prompt_carries_the_message(alembic_runner, session, fake_gateway):
    alembic_runner.upgrade("head")
    event = _make_event(session, sender="李四", content="周五之前把方案发我")
    task = _make_task(session, event)
    session.commit()

    orchestrator.run(session, task)

    assert len(fake_gateway) == 1
    system, user = fake_gateway[0]
    assert "json" in system.lower()
    assert "李四" in user
    assert "周五之前把方案发我" in user


def test_claim_moves_event_to_analyzing_before_the_model_call(
    alembic_runner, session, monkeypatch
):
    """``received`` → ``analyzing`` happens with the claim, so it survives a
    handler rollback (rule: retrying keeps the event analyzing)."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    _make_task(session, event)
    session.commit()

    seen = []

    def fake(system, user, **kwargs):
        seen.append(
            session.execute(
                select(Event.status).where(Event.id == event.id)
            ).scalar_one()
        )
        return _ok_result()

    monkeypatch.setattr(model_gateway, "generate", fake)

    assert worker.process_one(session, "w1") is True

    assert seen == ["analyzing"]
    assert _fresh(session, Event, event.id).status == "ready"


# --------------------------------------------------------------------------
# duplicate delivery
# --------------------------------------------------------------------------


def test_duplicate_delivery_writes_exactly_one_analysis_row(
    alembic_runner, session, monkeypatch
):
    """The same task delivered twice (a redelivery) must not create a second
    row, and the first analysis must win."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id = task.id
    session.commit()

    summaries = iter(["first delivery", "second delivery"])

    def fake(system, user, **kwargs):
        return _ok_result(summary=next(summaries))

    monkeypatch.setattr(model_gateway, "generate", fake)

    orchestrator.run(session, task)
    session.commit()

    from app.db import SessionLocal

    with SessionLocal() as other:
        replay = other.get(Task, task_id)
        orchestrator.run(other, replay)
        other.commit()

    rows = session.execute(select(EventAnalysis)).scalars().all()
    assert len(rows) == 1
    assert rows[0].summary == "first delivery"


# --------------------------------------------------------------------------
# failure → retry → success (the retrying-event-status rule)
# --------------------------------------------------------------------------


def test_retrying_event_stays_analyzing_then_becomes_ready(
    alembic_runner, session, monkeypatch
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id = task.id
    event_id = event.id
    session.commit()

    calls = {"n": 0}

    def flaky(system, user, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise model_gateway.GatewayError("upstream 503")
        return _ok_result()

    monkeypatch.setattr(model_gateway, "generate", flaky)

    # Attempt 1 fails retryably: task retrying, event must stay analyzing.
    assert worker.process_one(session, "w1") is True
    row = _fresh(session, Task, task_id)
    assert row.status == "retrying"
    assert row.attempts == 1
    # Rule: a retrying task does not move the event anywhere.
    assert _fresh(session, Event, event_id).status == "analyzing"
    assert session.execute(select(EventAnalysis)).first() is None

    # Attempt 2 succeeds.
    _release(session, task_id)
    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "succeeded"
    assert row.attempts == 2
    assert _fresh(session, Event, event_id).status == "ready"
    assert session.execute(select(EventAnalysis)).scalars().all()[0].event_id == event_id


def test_exhausted_retries_mark_event_analysis_failed(
    alembic_runner, session, monkeypatch
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id, event_id = task.id, event.id
    session.commit()

    def always_fails(system, user, **kwargs):
        raise model_gateway.EmptyCompletion("model returned empty content")

    monkeypatch.setattr(model_gateway, "generate", always_fails)

    for attempt in (1, 2, 3):
        assert worker.process_one(session, "w1") is True
        row = _fresh(session, Task, task_id)
        assert row.attempts == attempt
        if attempt < row.max_attempts:
            assert row.status == "retrying"
            # Still analyzing through every retry.
            assert _fresh(session, Event, event_id).status == "analyzing"
            _release(session, task_id)

    row = _fresh(session, Task, task_id)
    assert row.status == "failed"
    assert row.finished_at is not None
    assert _fresh(session, Event, event_id).status == "analysis_failed"
    assert session.execute(select(EventAnalysis)).first() is None


# --------------------------------------------------------------------------
# permanent errors fail on the first attempt
# --------------------------------------------------------------------------


def test_permanent_error_fails_on_the_first_attempt(
    alembic_runner, session, monkeypatch
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id, event_id = task.id, event.id
    session.commit()

    def rejected(system, user, **kwargs):
        raise model_gateway.PermanentTaskError("bad payload", status_code=422)

    monkeypatch.setattr(model_gateway, "generate", rejected)

    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "failed"
    assert row.attempts == 1  # no extra attempts burned
    assert _fresh(session, Event, event_id).status == "analysis_failed"


def test_malformed_model_output_is_permanent(alembic_runner, session, monkeypatch):
    """A schema error is a programming/model-contract error, not transient."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id = task.id
    session.commit()

    def not_json(system, user, **kwargs):
        return model_gateway.ModelResult(
            content="I cannot do that.",
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
        )

    monkeypatch.setattr(model_gateway, "generate", not_json)

    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "failed"
    assert row.attempts == 1


def test_parse_rejects_missing_summary():
    with pytest.raises(model_gateway.PermanentTaskError):
        analyze_event.parse_analysis('{"intent": "chat"}')


# --------------------------------------------------------------------------
# rate limiting: not a task failure, no attempt burned
# --------------------------------------------------------------------------


def test_rate_limit_does_not_consume_attempts_or_fail_the_task(
    alembic_runner, session, monkeypatch
):
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id, event_id = task.id, event.id
    session.commit()

    def limited(system, user, **kwargs):
        raise model_gateway.RateLimited(90)

    monkeypatch.setattr(model_gateway, "generate", limited)

    def forbidden(*args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("RateLimited must never reach finish.fail")

    monkeypatch.setattr(finish, "fail", forbidden)

    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "retrying"
    # The claim charged this attempt, but a 429 did no task work: the rate
    # limit refunds it, so the budget stays at its starting value.
    assert row.attempts == 0
    assert row.rate_limited_until is not None
    assert row.lease_until is not None
    wait = (row.rate_limited_until - _now()).total_seconds()
    assert 80 <= wait <= 100
    assert row.error and "rate limited" in row.error.lower()
    # Event is not touched by a rate limit: still analyzing.
    assert _fresh(session, Event, event_id).status == "analyzing"
    assert session.execute(select(EventAnalysis)).first() is None

    # The untouched budget is visible: the next claim is attempt 1.
    monkeypatch.setattr(model_gateway, "generate", lambda system, user, **kw: _ok_result())
    _release(session, task_id)
    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "succeeded"
    assert row.attempts == 1
    # Success must not leave the rate-limit notice behind.
    assert row.error is None
    assert row.rate_limited_until is None
    assert _fresh(session, Event, event_id).status == "ready"


class _NoRetryAfter429(Exception):
    """429-shaped exception with no ``retry_after`` attribute at all."""

    retryable = False
    rate_limited = True


@pytest.mark.parametrize(
    "exc",
    [
        model_gateway.RateLimited("garbage"),  # non-numeric
        model_gateway.RateLimited(0),  # a zero wait would be a tight loop
        model_gateway.RateLimited(None),  # absent value
        _NoRetryAfter429("no attribute"),
    ],
    ids=["non-numeric", "zero", "none", "missing"],
)
def test_unusable_retry_after_still_parks_the_task(
    alembic_runner, session, monkeypatch, exc
):
    """A bad ``retry_after`` must not crash the worker nor cause a hot loop."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id = task.id
    session.commit()

    def raises(system, user, **kwargs):
        raise exc

    monkeypatch.setattr(model_gateway, "generate", raises)

    # The 429 stays a handled outcome: no exception escapes process_one.
    assert worker.process_one(session, "w1") is True

    row = _fresh(session, Task, task_id)
    assert row.status == "retrying"
    assert row.attempts == 0
    # Floored wait, measured on the same (database) clock as claim_next. The
    # test container's clock can lag the host by ~1s, so comparing against the
    # host clock would shave that lag off the margin and flake.
    db_now = session.execute(select(func.now())).scalar_one()
    assert row.lease_until is not None
    assert (row.lease_until - db_now).total_seconds() >= worker.MIN_BACKOFF_SECONDS - 1
    assert (
        row.rate_limited_until - db_now
    ).total_seconds() >= worker.MIN_BACKOFF_SECONDS - 1


def test_repeated_rate_limits_never_spend_the_retry_budget(
    alembic_runner, session, monkeypatch
):
    """Three 429 cycles in a row leave ``attempts`` where it started."""
    alembic_runner.upgrade("head")
    event = _make_event(session)
    task = _make_task(session, event)
    task_id, event_id = task.id, event.id
    session.commit()

    def limited(system, user, **kwargs):
        raise model_gateway.RateLimited(45)

    monkeypatch.setattr(model_gateway, "generate", limited)

    for _ in range(3):
        assert worker.process_one(session, "w1") is True
        row = _fresh(session, Task, task_id)
        assert row.status == "retrying"
        assert row.attempts == 0  # refunded every cycle
        _release(session, task_id)

    # The provider recovers: the first real attempt succeeds.
    monkeypatch.setattr(model_gateway, "generate", lambda system, user, **kw: _ok_result())
    assert worker.process_one(session, "w1") is True
    row = _fresh(session, Task, task_id)
    assert row.status == "succeeded"
    assert row.attempts == 1
    assert _fresh(session, Event, event_id).status == "ready"


# --------------------------------------------------------------------------
# orchestrator dispatch
# --------------------------------------------------------------------------


def test_unknown_task_type_is_a_permanent_error(alembic_runner, session):
    alembic_runner.upgrade("head")
    task = create.create_task(session, "mystery_task", "mystery:1", {})
    session.commit()

    with pytest.raises(model_gateway.PermanentTaskError) as exc:
        orchestrator.run(session, task)

    # Task 7 branches on the attribute, not on the class.
    assert getattr(exc.value, "retryable", True) is False
