"""Task 11: put the distilled persona into the reply-generation prompt.

The rules this file pins down:

1. Only ``interaction`` and ``personality`` claims are rendered. ``memory``
   and ``procedure`` are facts and habits that may contradict the message
   being answered, and a persona block that argues with the current event is
   worse than no block at all.
2. ``build_persona_block`` never exceeds ``budget`` **characters** (Unicode
   code points), no matter how long a claim's text is. Truncation prefers a
   claim/sentence boundary and never splits an encoded character.
3. No active version — or an active version that is not ``ready`` — yields
   ``""``. The generation prompt then has no persona section at all, not an
   empty header, and generation still succeeds.
4. With an active ``ready`` version the captured system prompt carries the
   persona text plus the "match the style, do not invent facts" instruction.
"""

import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import model_gateway, worker
from app.models.event import Event
from app.models.persona import PersonaClaim, PersonaConflict, PersonaVersion
from app.models.reply_candidate import ReplyCandidate
from app.models.source import DataSource
from app.models.user import User
from app.super_agent import orchestrator
from app.super_agent.workflows.generate_reply import (
    SYSTEM_PROMPT,
    build_persona_block,
    build_user_prompt,
)
from app.tasks import create, idempotency

REQUEST_ID = "22222222-2222-2222-2222-222222222222"


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def schema(alembic_runner):
    alembic_runner.upgrade("head")
    return alembic_runner


def _make_user(session, *, email_suffix: str = "a") -> User:
    # uuid4 keeps two users in one test from colliding on the unique email.
    user = User(email=f"persona-{email_suffix}-{uuid4().hex}@example.com")
    session.add(user)
    session.flush()
    return user


def _make_version(
    session,
    user: User,
    *,
    status: str = "ready",
    claims: tuple[tuple[str, str], ...] = (),
    conflicts: tuple[tuple[str, str], ...] = (),
    version: int = 1,
) -> PersonaVersion:
    row = PersonaVersion(
        user_id=user.id,
        version=version,
        status=status,
        material_fingerprint=f"fp-{uuid4().hex}",
        material_count=3,
        pipeline_version="test",
    )
    session.add(row)
    session.flush()
    for dimension, text in claims:
        session.add(
            PersonaClaim(
                version_id=row.id,
                dimension=dimension,
                text=text,
                evidence_level="verbatim",
            )
        )
    for a, b in conflicts:
        session.add(PersonaConflict(version_id=row.id, a=a, b=b, note=""))
    session.flush()
    return row


INTERACTION_TEXT = "说话简短，先说结论。"
PERSONALITY_TEXT = "不喜欢客套，重视效率。"
PROCEDURE_TEXT = "每天早上先看邮件。"
MEMORY_TEXT = "住在杭州。"


@pytest.fixture
def active_version(session, schema):
    """A user whose ``ready`` version has one claim per dimension."""
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        claims=(
            ("interaction", INTERACTION_TEXT),
            ("personality", PERSONALITY_TEXT),
            ("procedure", PROCEDURE_TEXT),
            ("memory", MEMORY_TEXT),
        ),
    )
    user.active_persona_version_id = version.id
    session.flush()
    return SimpleNamespace(user_id=user.id, version_id=version.id)


def _make_event(
    session, user: User, *, content="明天下午三点能见面吗？"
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
    )
    session.add(event)
    session.flush()
    return event


def _make_task(session, event: Event) -> SimpleNamespace:
    return create.create_task(
        session,
        "reply_generation",
        idempotency.reply_generation(event.id, REQUEST_ID),
        {"event_id": event.id, "request_id": REQUEST_ID},
    )


@pytest.fixture
def fake_gateway(monkeypatch):
    calls = []

    def fake(system: str, user: str, **kwargs):
        calls.append((system, user))
        return model_gateway.ModelResult(
            content=json.dumps(["候选一", "候选二"]),
            provider="fake-provider",
            model="fake-model-1",
            input_tokens=23,
            output_tokens=17,
        )

    monkeypatch.setattr(model_gateway, "generate", fake)
    return calls


# --------------------------------------------------------------------------
# rule 1: only interaction + personality
# --------------------------------------------------------------------------


def test_only_interaction_and_personality_included(session, active_version):
    block = build_persona_block(session, user_id=active_version.user_id)

    assert "procedure" not in block
    assert "memory" not in block
    assert PROCEDURE_TEXT not in block
    assert MEMORY_TEXT not in block
    assert INTERACTION_TEXT in block
    assert PERSONALITY_TEXT in block


def test_interaction_lines_precede_personality_lines(session, active_version):
    block = build_persona_block(session, user_id=active_version.user_id)

    assert block.index(INTERACTION_TEXT) < block.index(PERSONALITY_TEXT)


def test_repeated_calls_render_identically(session, active_version):
    """Stable ordering: the same version must always yield the same bytes."""
    first = build_persona_block(session, user_id=active_version.user_id)
    second = build_persona_block(session, user_id=active_version.user_id)

    assert first == second


def test_version_with_only_memory_and_procedure_yields_empty_block(session, schema):
    """No eligible claim means no header either — nothing to say is said."""
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        claims=(("memory", MEMORY_TEXT), ("procedure", PROCEDURE_TEXT)),
    )
    user.active_persona_version_id = version.id
    session.flush()

    assert build_persona_block(session, user_id=user.id) == ""


# --------------------------------------------------------------------------
# rule 2: the block never exceeds its character budget
# --------------------------------------------------------------------------


# 800 repetitions of a 20-character sentence: far past any budget.
LONG_CLAIM = "这是一句很长的句子，用来撑爆预算。" * 800


@pytest.mark.parametrize("budget", [2000, 500, 120, 40])
def test_block_never_exceeds_budget_even_with_long_claims(session, schema, budget):
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        claims=(
            ("interaction", LONG_CLAIM),
            ("personality", LONG_CLAIM),
        ),
    )
    user.active_persona_version_id = version.id
    session.flush()

    block = build_persona_block(session, user_id=user.id, budget=budget)

    assert len(block) <= budget


def test_budget_counts_characters_not_bytes(session, schema):
    """2000 means 2000 Unicode code points; Chinese text is not byte-sized.

    If the builder counted UTF-8 bytes the block would stop far earlier, so a
    block whose byte length exceeds the budget proves character counting.
    """
    user = _make_user(session)
    version = _make_version(
        session, user, claims=(("interaction", LONG_CLAIM),)
    )
    user.active_persona_version_id = version.id
    session.flush()

    block = build_persona_block(session, user_id=user.id, budget=2000)

    assert len(block) <= 2000
    assert len(block.encode("utf-8")) > 2000


def test_truncation_never_splits_a_multibyte_character(session, schema):
    user = _make_user(session)
    version = _make_version(
        session, user, claims=(("interaction", LONG_CLAIM),)
    )
    user.active_persona_version_id = version.id
    session.flush()

    block = build_persona_block(session, user_id=user.id, budget=777)

    assert len(block) <= 777
    # Round-tripping proves every character is whole (a split code point
    # would surface as U+FFFD).
    assert block.encode("utf-8").decode("utf-8") == block
    assert "�" not in block


def test_truncation_ends_at_a_sentence_boundary(session, schema):
    """Cut where the text allows it, then mark the cut with an ellipsis."""
    user = _make_user(session)
    version = _make_version(
        session, user, claims=(("interaction", LONG_CLAIM),)
    )
    user.active_persona_version_id = version.id
    session.flush()

    block = build_persona_block(session, user_id=user.id, budget=900)

    assert len(block) <= 900
    assert block.endswith("…")
    # LONG_CLAIM's sentence terminator is '。', so the cut lands right after
    # one of them rather than mid-sentence.
    assert block[-2] == "。"


def _single_claim_block(session, text: str, *, budget: int) -> str:
    user = _make_user(session)
    version = _make_version(session, user, claims=(("interaction", text),))
    user.active_persona_version_id = version.id
    session.flush()
    return build_persona_block(session, user_id=user.id, budget=budget)


def test_truncation_keeps_a_base_character_with_its_combining_marks(session, schema):
    """``é`` (e + U+0301) must never lose its mark to a truncation cut."""
    # Built from escapes so the source keeps the decomposed form explicit.
    decomposed = "e" + "\u0301"
    block = _single_claim_block(session, decomposed * 1000, budget=500)

    assert block.endswith("…")
    assert block[-2] == "\u0301"


def test_truncation_never_leaves_a_dangling_zwj(session, schema):
    """A ZWJ sequence must not be cut between the joiner and its joined glyph."""
    zwj = "\u200d"
    text = ("\U0001F469" + zwj + "\U0001F4BB") * 500  # woman, ZWJ, laptop
    block = _single_claim_block(session, text, budget=400)

    assert len(block) <= 400
    assert zwj + "…" not in block
    assert block[-2] != zwj


def test_tiny_budget_yields_empty_block(session, active_version):
    """Even the header cannot fit -> degrade to no persona block at all."""
    assert build_persona_block(session, user_id=active_version.user_id, budget=5) == ""


# --------------------------------------------------------------------------
# budget coercion: config may hand us a string or a float
# --------------------------------------------------------------------------


def test_numeric_string_budget_is_coerced(session, active_version):
    block = build_persona_block(session, user_id=active_version.user_id, budget="2000")

    assert INTERACTION_TEXT in block
    assert len(block) <= 2000


def test_float_budget_is_coerced(session, active_version):
    block = build_persona_block(
        session, user_id=active_version.user_id, budget=2000.9
    )

    assert INTERACTION_TEXT in block


def test_non_numeric_budget_returns_empty_and_warns(
    session, active_version, caplog
):
    # ``alembic upgrade`` runs ``fileConfig`` in this process, and its default
    # ``disable_existing_loggers=True`` disables loggers created before it —
    # including the app's module loggers. Re-enable just for the capture.
    logger = logging.getLogger("app.super_agent.workflows.generate_reply")
    was_disabled = logger.disabled
    logger.disabled = False
    try:
        with caplog.at_level("WARNING", logger=logger.name):
            block = build_persona_block(
                session, user_id=active_version.user_id, budget="lots"
            )
    finally:
        logger.disabled = was_disabled

    assert block == ""
    assert any(
        "persona budget" in record.getMessage() for record in caplog.records
    )


# --------------------------------------------------------------------------
# conflicts: lowest priority, hint only, never pick a side
# --------------------------------------------------------------------------


CONFLICT_A = "喜欢直接说结论"
CONFLICT_B = "喜欢先铺垫再说"


def test_conflicts_are_rendered_with_a_no_side_instruction(session, schema):
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        claims=(("interaction", INTERACTION_TEXT),),
        conflicts=((CONFLICT_A, CONFLICT_B),),
    )
    user.active_persona_version_id = version.id
    session.flush()

    block = build_persona_block(session, user_id=user.id)

    assert CONFLICT_A in block
    assert CONFLICT_B in block
    assert "do not take a side" in block.lower()
    assert len(block) <= 2000


def test_conflicts_are_dropped_before_claims_are_shrunk(session, schema):
    """A tight budget drops the conflict hint; the voice is not shrunk for it."""
    base_user = _make_user(session)
    base_version = _make_version(
        session, base_user, claims=(("interaction", LONG_CLAIM),)
    )
    base_user.active_persona_version_id = base_version.id
    session.flush()
    base = build_persona_block(session, user_id=base_user.id, budget=600)

    conflict_user = _make_user(session)
    conflict_version = _make_version(
        session,
        conflict_user,
        claims=(("interaction", LONG_CLAIM),),
        conflicts=((CONFLICT_A, CONFLICT_B),),
    )
    conflict_user.active_persona_version_id = conflict_version.id
    session.flush()
    tight = build_persona_block(session, user_id=conflict_user.id, budget=600)

    assert tight == base
    assert "do not take a side" not in tight.lower()


# --------------------------------------------------------------------------
# rule 3: no usable version -> empty string, generation unchanged
# --------------------------------------------------------------------------


def test_no_active_version_returns_empty(session, schema):
    user = _make_user(session)
    _make_version(session, user, claims=(("interaction", INTERACTION_TEXT),))

    assert user.active_persona_version_id is None
    assert build_persona_block(session, user_id=user.id) == ""


def test_unknown_user_returns_empty(session, schema):
    assert build_persona_block(session, user_id=987654321) == ""


def test_building_version_is_treated_as_absent(session, schema):
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        status="building",
        claims=(("interaction", INTERACTION_TEXT),),
    )
    user.active_persona_version_id = version.id
    session.flush()

    assert build_persona_block(session, user_id=user.id) == ""


def test_failed_version_is_treated_as_absent(session, schema):
    user = _make_user(session)
    version = _make_version(
        session,
        user,
        status="failed",
        claims=(("interaction", INTERACTION_TEXT),),
    )
    user.active_persona_version_id = version.id
    session.flush()

    assert build_persona_block(session, user_id=user.id) == ""


def test_another_users_version_is_treated_as_absent(session, schema):
    """The pointer is user-scoped even if stale data points elsewhere."""
    owner = _make_user(session, email_suffix="owner")
    other = _make_user(session, email_suffix="other")
    version = _make_version(
        session, owner, claims=(("interaction", INTERACTION_TEXT),)
    )
    other.active_persona_version_id = version.id
    session.flush()

    assert build_persona_block(session, user_id=other.id) == ""


def test_generation_works_without_persona(session, schema, fake_gateway):
    user = _make_user(session)
    event = _make_event(session, user)
    task = _make_task(session, event)
    session.commit()

    result = orchestrator.run(session, task)
    session.commit()

    assert result.details.candidate_ids
    # Scope to this event; the table is shared across the worker's suite.
    rows = session.execute(
        select(ReplyCandidate).where(ReplyCandidate.event_id == event.id)
    ).scalars().all()
    assert len(rows) == 2

    system, _user_prompt = fake_gateway[0]
    # Byte-identical to the pre-persona prompt: no empty persona header.
    assert system == SYSTEM_PROMPT


# --------------------------------------------------------------------------
# rule 4: the active ready version reaches the system prompt
# --------------------------------------------------------------------------


def test_persona_block_present_when_active(
    session, schema, fake_gateway, active_version
):
    user = session.get(User, active_version.user_id)
    event = _make_event(session, user, content="周五之前把方案发我")
    task = _make_task(session, event)
    session.commit()

    orchestrator.run(session, task)

    system, user_prompt = fake_gateway[0]
    assert INTERACTION_TEXT in system
    assert PERSONALITY_TEXT in system
    assert "do not invent facts" in system.lower()
    # The persona section is an addition to, not a replacement for, the rules.
    assert SYSTEM_PROMPT in system
    # And the event block is still the user message.
    assert "周五之前把方案发我" in user_prompt
    assert build_user_prompt(event, None) == user_prompt


def test_persona_section_precedes_the_event_block(
    session, schema, fake_gateway, active_version
):
    """The persona lives in the system message; the event stays in the user turn."""
    user = session.get(User, active_version.user_id)
    event = _make_event(session, user)
    task = _make_task(session, event)
    session.commit()

    orchestrator.run(session, task)

    system, user_prompt = fake_gateway[0]
    assert INTERACTION_TEXT in system
    assert INTERACTION_TEXT not in user_prompt
    assert event.content in user_prompt
