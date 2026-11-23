"""Task 12: the usage endpoint.

The trap this task exists to close: model usage is not a per-row fact.

* ``event_analysis`` happens to write one row per call.
* ``reply_candidates`` writes up to three rows for one generation call, and
  **each row carries the whole call's** ``input_tokens``/``output_tokens`` —
  so ``SUM`` over that table reports 3x (a reviewed example: one 23-token call
  producing three candidates sums to 69).
* persona distillation stored its token counts nowhere at all (five provider
  calls per build, no token column in any business table).

The design therefore records one ``model_calls`` row per answered provider
call at the gateway (:mod:`app.usage`). What the tests pin:

1. Totals count **calls**, not rows — one generation with three candidates is
   exactly one call and 23 input tokens, while the candidate rows sum to 69.
2. Both ``from`` and ``to`` are required and an inverted range is a 422.
3. Absence is zero, not omission: every day in the range appears.
4. Every number is scoped to one user.
5. Persona distillation is five calls (four dimensions + the conflict pass)
   and is reported as such.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, inspect, select

from app import model_gateway, usage
from app.models.event import Event
from app.models.model_call import ModelCall
from app.models.reply_candidate import ReplyCandidate
from app.models.source import DataSource
from app.models.user import User
from app.super_agent.workflows import generate_reply
from app.super_agent.workflows.distill_persona import GatewayLLMClient, run_distill
from app.tasks import create
from mem.persona.extract import DIMENSIONS

MATERIAL_CONTENT = "我喜欢周末去爬山，尤其是早上。"

#: One claim per dimension; every quote is a substring of MATERIAL_CONTENT.
#: (Same fixture as test_distill_persona, so a valid distill stays valid.)
DEFAULT_CLAIMS = {
    "procedure": [
        {
            "text": "做事先定计划",
            "evidence_level": "impression",
            "quote": "我喜欢周末去爬山",
        }
    ],
    "interaction": [
        {
            "text": "说话简短",
            "evidence_level": "impression",
            "quote": "尤其是早上",
        }
    ],
    "memory": [
        {
            "text": "记得爬山",
            "evidence_level": "verbatim",
            "quote": "我喜欢周末去爬山",
        }
    ],
    "personality": [
        {
            "text": "重视健康",
            "evidence_level": "impression",
            "quote": "尤其是早上",
        }
    ],
}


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


def _utc(year, month, day, hour=12):
    return datetime(year, month, day, hour, tzinfo=timezone.utc)


def _add_call(
    session,
    user,
    *,
    task_type="event_analysis",
    created_at,
    input_tokens=10,
    output_tokens=5,
):
    row = ModelCall(
        user_id=user.id,
        task_type=task_type,
        provider="fake-provider",
        model="fake-model",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        created_at=created_at,
    )
    session.add(row)
    return row


@pytest.fixture
def seeded_calls(client):
    """Ten of ``user``'s calls across November 2026, plus another user's noise."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        user = User(email="usage-owner@example.com")
        other = User(email="usage-other@example.com")
        session.add_all([user, other])
        session.flush()

        # 10 calls for the owner: 4 event_analysis, 3 reply_generation,
        # 3 persona_distillation, spread over four days.
        _add_call(session, user, created_at=_utc(2026, 11, 1, 8))
        _add_call(session, user, created_at=_utc(2026, 11, 1, 9))
        _add_call(session, user, created_at=_utc(2026, 11, 2, 10))
        _add_call(session, user, created_at=_utc(2026, 11, 15, 11))
        for day in (2, 20, 21):
            _add_call(
                session,
                user,
                task_type="reply_generation",
                created_at=_utc(2026, 11, day, 12),
                input_tokens=23,
                output_tokens=7,
            )
        for day in (21, 22, 22):
            _add_call(
                session,
                user,
                task_type="persona_distillation",
                created_at=_utc(2026, 11, day, 13),
                input_tokens=100,
                output_tokens=50,
            )

        # Noise that must never appear in the owner's report.
        _add_call(
            session,
            other,
            task_type="reply_generation",
            created_at=_utc(2026, 11, 1, 8),
            input_tokens=999,
            output_tokens=999,
        )

        session.commit()
        return SimpleNamespace(user_id=user.id, other_user_id=other.id)


def _seed_event(session):
    user = User(email=f"usage-{datetime.now().timestamp()}@example.com")
    session.add(user)
    session.flush()
    source = DataSource(user_id=user.id, kind="generic_text", label="test")
    session.add(source)
    session.flush()
    event = Event(
        user_id=user.id,
        source_id=source.id,
        external_id=None,
        happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
        sender="张三",
        content="明天下午三点能见面吗？",
        status="ready",
    )
    session.add(event)
    session.flush()
    return event


def _mock_gateway(monkeypatch, handler):
    """Install a real Gateway (MockTransport) as the module-level default."""
    gateway = model_gateway.Gateway(
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key="sk-test-do-not-log",
        transport=httpx.MockTransport(handler),
    )
    monkeypatch.setattr(model_gateway, "_default_gateway", gateway)
    return gateway


def _chat_response(content, *, prompt_tokens=11, completion_tokens=7):
    return httpx.Response(
        200,
        json={
            "model": "test-model-2026",
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            },
        },
    )


def _usage_rows(user_id):
    from app.db import SessionLocal

    with SessionLocal() as session:
        return session.execute(
            select(ModelCall)
            .where(ModelCall.user_id == user_id)
            .order_by(ModelCall.id)
        ).scalars().all()


def _today_range() -> str:
    """A range that certainly contains DB ``now()`` (no midnight race)."""
    today = datetime.now(timezone.utc).date()
    return f"from={today - timedelta(days=1)}&to={today + timedelta(days=1)}"


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------


def test_model_calls_table_has_created_at(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    columns = {column["name"] for column in inspect(engine).get_columns("model_calls")}
    assert {
        "id",
        "user_id",
        "task_type",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "created_at",
    } <= columns


# --------------------------------------------------------------------------
# the endpoint contract
# --------------------------------------------------------------------------


def test_usage_aggregates_by_day_and_type(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2026-11-01&to=2026-11-30"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_calls"] == 10
    assert "event_analysis" in body["by_type"]


def test_totals_and_breakdowns_are_exact(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2026-11-01&to=2026-11-30"
    ).json()

    # 4 analysis (10/5) + 3 replies (23/7) + 3 distillations (100/50).
    assert resp["total_calls"] == 10
    assert resp["total_input_tokens"] == 4 * 10 + 3 * 23 + 3 * 100
    assert resp["total_output_tokens"] == 4 * 5 + 3 * 7 + 3 * 50

    analysis = resp["by_type"]["event_analysis"]
    assert analysis == {"calls": 4, "input_tokens": 40, "output_tokens": 20}
    assert resp["by_type"]["reply_generation"] == {
        "calls": 3,
        "input_tokens": 69,
        "output_tokens": 21,
    }

    days = {entry["date"]: entry for entry in resp["by_day"]}
    assert days["2026-11-01"] == {
        "date": "2026-11-01",
        "calls": 2,
        "input_tokens": 20,
        "output_tokens": 10,
    }
    # 30 days requested, 30 days returned.
    assert len(resp["by_day"]) == 30
    assert [entry["date"] for entry in resp["by_day"]] == sorted(days)


def test_missing_from_is_422(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}&to=2026-11-30"
    )
    assert resp.status_code == 422


def test_missing_to_is_422(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}&from=2026-11-01"
    )
    assert resp.status_code == 422


def test_inverted_range_is_422(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2026-11-30&to=2026-11-01"
    )
    assert resp.status_code == 422


def test_range_longer_than_a_year_is_422(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2024-01-01&to=2026-11-30"
    )
    assert resp.status_code == 422


def test_extreme_to_date_does_not_overflow(client, seeded_calls):
    """``to=9999-12-31`` must not become a 500 via ``date + 1 day``."""
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=9999-12-30&to=9999-12-31"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert [entry["date"] for entry in body["by_day"]] == [
        "9999-12-30",
        "9999-12-31",
    ]
    assert body["total_calls"] == 0


def test_days_without_usage_are_reported_as_zero(client, seeded_calls):
    resp = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2026-11-01&to=2026-11-03"
    ).json()
    days = {entry["date"]: entry for entry in resp["by_day"]}
    assert set(days) == {"2026-11-01", "2026-11-02", "2026-11-03"}
    assert days["2026-11-03"] == {
        "date": "2026-11-03",
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
    }


def test_usage_is_scoped_to_one_user(client, seeded_calls):
    other = client.get(
        f"/api/usage?user_id={seeded_calls.other_user_id}"
        "&from=2026-11-01&to=2026-11-30"
    ).json()
    assert other["total_calls"] == 1
    assert other["total_input_tokens"] == 999

    owner = client.get(
        f"/api/usage?user_id={seeded_calls.user_id}"
        "&from=2026-11-01&to=2026-11-30"
    ).json()
    assert owner["total_calls"] == 10  # the other user's row is not included
    assert owner["total_input_tokens"] != 999


# --------------------------------------------------------------------------
# the trap: calls, not rows
# --------------------------------------------------------------------------


def test_one_generation_with_three_candidates_counts_as_one_call(
    client, monkeypatch
):
    """The exact case a previous review measured: 3 candidates, 1 call.

    The candidate rows carry 23 input tokens each (69 in total); the usage
    report must say 23 — because the user paid for one call, not three.
    """
    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        event = _seed_event(session)
        task = create.create_task(
            session,
            "reply_generation",
            "reply-generation:usage-test:1",
            {"event_id": event.id, "request_id": "req-usage-test-1"},
        )
        session.commit()
        event_id, user_id, task_id = event.id, event.user_id, task.id

    def handler(request: httpx.Request) -> httpx.Response:
        return _chat_response(
            json.dumps(["候选一", "候选二", "候选三"], ensure_ascii=False),
            prompt_tokens=23,
            completion_tokens=7,
        )

    _mock_gateway(monkeypatch, handler)

    with SessionLocal() as session:
        task = session.get(Task, task_id)
        generate_reply.run(session, task)
        session.commit()

        candidates = session.execute(
            select(ReplyCandidate).where(ReplyCandidate.event_id == event_id)
        ).scalars().all()
        assert len(candidates) == 3
        # The trap, stated as data: summing rows triples the call's input.
        assert sum(row.input_tokens for row in candidates) == 69
        assert sum(row.output_tokens for row in candidates) == 21

    resp = client.get(
        f"/api/usage?user_id={user_id}&{_today_range()}"
    ).json()

    assert resp["total_calls"] == 1
    assert resp["total_input_tokens"] == 23
    assert resp["total_output_tokens"] == 7
    assert resp["by_type"]["reply_generation"] == {
        "calls": 1,
        "input_tokens": 23,
        "output_tokens": 7,
    }
    today = datetime.now(timezone.utc).date().isoformat()
    days = {entry["date"]: entry for entry in resp["by_day"]}
    assert days[today]["calls"] == 1
    assert days[today]["input_tokens"] == 23


def test_persona_distillation_counts_every_provider_call(client, monkeypatch):
    """Four dimension passes plus the conflict pass: five calls, not one task."""
    from app.db import SessionLocal

    with SessionLocal() as session:
        user = User(email="distill-usage@example.com")
        session.add(user)
        session.flush()
        for _ in range(3):
            source = DataSource(user_id=user.id, kind="generic_text", label="test")
            session.add(source)
            session.flush()
            session.add(
                Event(
                    user_id=user.id,
                    source_id=source.id,
                    external_id=None,
                    happened_at=datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc),
                    sender="张三",
                    content=MATERIAL_CONTENT,
                    status="ready",
                )
            )
        session.commit()
        user_id = user.id

    prompts_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        system = payload["messages"][0]["content"]
        user_prompt = payload["messages"][1]["content"]
        prompts_seen.append(system)

        if "矛盾检测器" in system:
            return _chat_response(
                json.dumps({"conflicts": []}, ensure_ascii=False),
                prompt_tokens=30,
                completion_tokens=5,
            )
        for dimension in DIMENSIONS:
            if f"维度：{dimension}" in user_prompt:
                return _chat_response(
                    json.dumps(
                        {"claims": DEFAULT_CLAIMS[dimension]}, ensure_ascii=False
                    ),
                    prompt_tokens=40,
                    completion_tokens=10,
                )
        return _chat_response(
            json.dumps({"claims": []}, ensure_ascii=False),
            prompt_tokens=40,
            completion_tokens=10,
        )

    _mock_gateway(monkeypatch, handler)

    with SessionLocal() as session:
        run_distill(session, user_id, gateway=GatewayLLMClient())

    # One call per dimension plus one conflict pass.
    assert len(prompts_seen) == 5

    rows = _usage_rows(user_id)
    assert len(rows) == 5
    assert {row.task_type for row in rows} == {"persona_distillation"}
    assert sum(row.input_tokens for row in rows) == 4 * 40 + 30
    assert sum(row.output_tokens for row in rows) == 4 * 10 + 5

    resp = client.get(f"/api/usage?user_id={user_id}&{_today_range()}").json()
    assert resp["total_calls"] == 5
    assert resp["by_type"]["persona_distillation"]["calls"] == 5


# --------------------------------------------------------------------------
# every workflow is accounted at the gateway
# --------------------------------------------------------------------------


def test_event_analysis_records_one_call(client, monkeypatch):
    """Design acceptance #19: one analyzed event is one call in the report."""
    from app.db import SessionLocal
    from app.super_agent import orchestrator
    from app.models.task import Task

    with SessionLocal() as session:
        event = _seed_event(session)
        task = create.create_task(
            session,
            "event_analysis",
            "event-analysis:usage-test:1",
            {"event_id": event.id},
        )
        session.commit()
        event_id, user_id, task_id = event.id, event.user_id, task.id

    _mock_gateway(
        monkeypatch,
        lambda request: _chat_response(
            json.dumps({"summary": "想约见面", "intent": "约见面"}, ensure_ascii=False),
            prompt_tokens=17,
            completion_tokens=9,
        ),
    )

    with SessionLocal() as session:
        orchestrator.run(session, session.get(Task, task_id))
        session.commit()

    rows = _usage_rows(user_id)
    assert len(rows) == 1
    assert rows[0].task_type == "event_analysis"
    assert (rows[0].input_tokens, rows[0].output_tokens) == (17, 9)

    resp = client.get(f"/api/usage?user_id={user_id}&{_today_range()}").json()
    assert resp["total_calls"] == 1
    assert resp["by_type"]["event_analysis"] == {
        "calls": 1,
        "input_tokens": 17,
        "output_tokens": 9,
    }


# --------------------------------------------------------------------------
# recording policy
# --------------------------------------------------------------------------


def test_gateway_call_without_a_usage_context_is_not_recorded(
    client, monkeypatch
):
    """No context means no owner: not attributed, but counted as uncounted."""
    usage.reset_stats()
    _mock_gateway(monkeypatch, lambda request: _chat_response("ok"))

    model_gateway.generate("system", "user")

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(
            select(func.count()).select_from(ModelCall)
        ).scalar_one() == 0

    assert usage.recording_stats()["uncounted_calls"] == 1
    resp = client.get(f"/api/usage?user_id=1&{_today_range()}").json()
    assert resp["uncounted_calls"] == 1
    assert resp["recording_failures"] == 0


def test_recording_failure_is_visible_in_the_usage_response(
    client, monkeypatch
):
    """A swallowed accounting failure must flag the totals, not hide in a log."""
    usage.reset_stats()
    _mock_gateway(monkeypatch, lambda request: _chat_response("still works"))

    def broken(*args, **kwargs):
        raise RuntimeError("accounting database down")

    monkeypatch.setattr(usage, "_persist", broken)

    with usage.record_model_calls(424242, "event_analysis"):
        result = model_gateway.generate("system", "user")
    assert result.content == "still works"  # the model call is unaffected

    resp = client.get(f"/api/usage?user_id=424242&{_today_range()}").json()
    assert resp["total_calls"] == 0
    assert resp["recording_failures"] == 1
    assert resp["uncounted_calls"] == 0


def test_non_json_success_body_is_counted_with_zero_tokens(
    client, monkeypatch
):
    """The provider answered (and billed); the call must still be counted."""
    from app.db import SessionLocal

    usage.reset_stats()
    with SessionLocal() as session:
        user = User(email="non-json-usage@example.com")
        session.add(user)
        session.commit()
        user_id = user.id

    _mock_gateway(
        monkeypatch,
        lambda request: httpx.Response(200, text="this is not json"),
    )

    with pytest.raises(model_gateway.GatewayError):
        with usage.record_model_calls(user_id, "event_analysis"):
            model_gateway.generate("system", "user")

    rows = _usage_rows(user_id)
    assert len(rows) == 1
    assert (rows[0].input_tokens, rows[0].output_tokens) == (0, 0)

    resp = client.get(f"/api/usage?user_id={user_id}&{_today_range()}").json()
    assert resp["total_calls"] == 1
    assert resp["total_input_tokens"] == 0


def test_failed_provider_response_is_not_recorded(client, monkeypatch):
    _mock_gateway(
        monkeypatch, lambda request: httpx.Response(500, json={"error": "boom"})
    )

    with pytest.raises(model_gateway.GatewayError):
        with usage.record_model_calls(1, "event_analysis"):
            model_gateway.generate("system", "user")

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.execute(
            select(func.count()).select_from(ModelCall)
        ).scalar_one() == 0


def test_recording_failure_does_not_break_a_successful_call(
    client, monkeypatch, caplog
):
    """An accounting outage must not turn a good model answer into an error."""
    _mock_gateway(monkeypatch, lambda request: _chat_response("still works"))

    def broken(*args, **kwargs):
        raise RuntimeError("accounting database down")

    monkeypatch.setattr(usage, "_persist", broken)
    # Alembic's fileConfig disables existing loggers for the rest of the
    # session; re-enable this one so the assertion sees the gateway's record.
    monkeypatch.setattr(logging.getLogger("app.usage"), "disabled", False)

    with caplog.at_level("ERROR", logger="app.usage"):
        with usage.record_model_calls(1, "event_analysis"):
            result = model_gateway.generate("system", "user")

    assert result.content == "still works"
    assert any("could not record model call usage" in record.message
               for record in caplog.records)
