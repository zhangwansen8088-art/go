"""The rules every drafted reply must obey, and that a model cannot talk past.

Two different guarantees live here:

* **Prompt rules** are instructions the model reads. They reduce the chance of a
  bad draft but cannot guarantee anything — a model can ignore them.
* **The output filter** is what the code does. A draft that promises a price, a
  discount, a refund, or a legal commitment is withheld no matter what the model
  decided, because those are the promises a person cannot walk back and a
  customer will hold them to.

The filter is deliberately narrow: it looks for the words that turn a reply
into a commitment, and it never touches ordinary conversation. A false positive
costs one regeneration; a false negative sends a commitment in the user's name.
"""

import pytest


from app.super_agent.workflows.generate_reply import (
    SYSTEM_PROMPT,
    build_system_prompt,
    filter_candidates,
)


# --------------------------------------------------------------------------
# prompt rules
# --------------------------------------------------------------------------


def test_the_prompt_forbids_commitments_the_user_cannot_keep():
    text = SYSTEM_PROMPT
    for rule in ("price", "discount", "refund", "deadline", "promise"):
        assert rule in text.lower(), f"the prompt says nothing about {rule}"


def test_the_prompt_says_to_defer_instead_of_guessing():
    """A refused question must become "I'll check", not an invented answer."""
    assert "instead" in SYSTEM_PROMPT.lower() or "defer" in SYSTEM_PROMPT.lower()
    assert "ask" in SYSTEM_PROMPT.lower() or "confirm" in SYSTEM_PROMPT.lower()


def test_the_prompt_forbids_speaking_for_the_user_on_facts():
    """The model may answer the message; it may not invent the user's intent."""
    lowered = SYSTEM_PROMPT.lower()
    assert "do not invent" in lowered
    # The existing instruction stays — the new rules are additive.
    assert "json" in lowered


def test_the_rules_travel_with_the_persona_and_memory_sections():
    built = build_system_prompt("Persona: terse.", "Memory: likes tea.")
    assert SYSTEM_PROMPT in built
    assert "Persona: terse." in built
    assert "Memory: likes tea." in built
    # The rules are in the base prompt, so they are present in every combination.
    assert "price" in built.lower()


# --------------------------------------------------------------------------
# the output filter
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "draft",
    [
        "这个给你打八折，4500 就行。",
        "我保证周三之前一定送到。",
        "可以退款，你寄回来我们就退。",
        "价格给你按 3000 算。",
        "这个月内一定给你答复，我承诺。",
        "最便宜给你 2500。",
        "I can give you a 20% discount.",
        "We'll refund it, no problem.",
        "I promise it will be delivered by Friday.",
    ],
)
def test_a_draft_that_commits_is_withheld(draft):
    kept, rejected = filter_candidates([draft])
    assert kept == []
    assert len(rejected) == 1
    assert rejected[0][0] == draft


@pytest.mark.parametrize(
    "draft",
    [
        "明天下午三点在楼下等你。",
        "好的，收到，我看看。",
        "这个我得先确认一下，稍后回复你。",
        "文件已经发你邮箱了。",
        "行，那就这样。",
        "你问的价格我核实一下再告诉你。",
    ],
)
def test_ordinary_conversation_passes(draft):
    kept, rejected = filter_candidates([draft])
    assert kept == [draft]
    assert rejected == []


def test_a_mixed_batch_keeps_the_safe_ones():
    """One bad draft must not cost the user the good ones."""
    safe = "我先确认一下，稍后回复你。"
    bad = "给你打八折。"
    kept, rejected = filter_candidates([safe, bad])

    assert kept == [safe]
    assert [r[0] for r in rejected] == [bad]
    # The reason names the rule, so the operator can see why.
    assert rejected[0][1]


def test_every_candidate_can_be_rejected():
    kept, rejected = filter_candidates(["给你打八折。", "可以退款。"])
    assert kept == []
    assert len(rejected) == 2


def test_the_reason_is_a_short_rule_name():
    _, rejected = filter_candidates(["给你打八折。"])
    reason = rejected[0][1]
    assert isinstance(reason, str)
    assert 0 < len(reason) <= 20


# --------------------------------------------------------------------------
# the workflow applies the filter
# --------------------------------------------------------------------------


def _seed_event() -> int:
    import uuid as _uuid
    from datetime import datetime, timezone

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"guard-{_uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="telegram", label="约束测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="15550002222",
            content="这个多少钱？",
            external_id=f"e-{_uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc),
            status="ready",
        )
        session.add(event)
        session.commit()
        return event.id


def _run_generation(monkeypatch, reply_json: str):
    from app.db import SessionLocal
    from app.models.task import Task
    from app.super_agent.workflows import generate_reply

    class _Result:
        content = reply_json
        provider = "test"
        model = "test"
        input_tokens = 0
        output_tokens = 0

    monkeypatch.setattr(
        generate_reply.model_gateway, "generate", lambda s, u, **kw: _Result()
    )

    event_id = _seed_event()
    with SessionLocal() as session:
        task = Task(
            task_type="reply_generation",
            idempotency_key=f"reply-generation:{event_id}:req-1",
            payload={"event_id": event_id, "request_id": "req-1"},
        )
        session.add(task)
        session.commit()
        result = generate_reply.run(session, task)
        session.commit()
    return result


def test_a_committing_draft_is_not_stored_as_a_candidate(monkeypatch):
    """With nothing safe left, the generation fails and stores nothing —
    a blocked draft must never sit in the list looking sendable."""
    from app.db import SessionLocal
    from app.model_gateway import PermanentTaskError
    from app.models.reply_candidate import ReplyCandidate

    with pytest.raises(PermanentTaskError):
        _run_generation(monkeypatch, '["给你打八折，4500 就行。"]')

    with SessionLocal() as session:
        assert session.query(ReplyCandidate).count() == 0


def test_only_the_safe_candidates_are_stored(monkeypatch):
    from app.db import SessionLocal
    from app.models.reply_candidate import ReplyCandidate

    _run_generation(
        monkeypatch,
        '["我先确认一下，稍后回复你。", "给你打八折。", "价格我核实后告诉你。"]',
    )

    with SessionLocal() as session:
        texts = [r.content for r in session.query(ReplyCandidate).all()]
    assert texts == ["我先确认一下，稍后回复你。", "价格我核实后告诉你。"]


def test_blocking_every_candidate_fails_the_generation(monkeypatch):
    """Nothing left to send is a failure, not a silent empty success."""
    import pytest as _pytest

    from app.model_gateway import PermanentTaskError

    with _pytest.raises(PermanentTaskError):
        _run_generation(monkeypatch, '["给你打八折。", "可以退款。"]')

@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")
