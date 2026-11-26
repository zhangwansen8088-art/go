"""Task 10: persona distillation into PostgreSQL.

Contract requirements pinned here (each comes from a design review):

1. **No transaction spans the model calls.** A fake gateway asserts the
   session is transaction-free and that the ``building`` version row is already
   committed and visible from another connection while the model "works".
2. **Material fingerprint idempotency.** The same live ``ready`` event ids
   return the existing version; a second click adds no version and no model
   call.
3. **Soft-deleted events are not material.** A ``deleted_at`` event cannot
   contribute claims, evidence or to the fingerprint.
4. **Every claim needs evidence.** A quote that only matches when the corpus
   is stitched across two events is dropped before it is written.
5. **Versions are immutable and switchable.** A new distillation gets the next
   version number; a failure marks the new version ``failed`` and leaves the
   active one untouched; activating a ``building``/``failed`` version is
   refused.

Plus the reuse boundary: the workflow imports ``mem.persona.extract`` /
``validate`` / ``merge`` and never ``mem.persona.persist`` / ``resolve``.
"""

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from app import model_gateway, persona_store
from app.models.event import Event
from app.models.persona import (
    PersonaClaim,
    PersonaClaimEvidence,
    PersonaConflict,
    PersonaVersion,
)
from app.models.source import DataSource
from app.models.task import Task
from app.models.user import User
from app.super_agent.workflows.distill_persona import (
    _load_material,
    run_distill,
)
from mem.persona.extract import DIMENSIONS

MATERIAL_CONTENT = "我喜欢周末去爬山，尤其是早上。"

#: One claim per dimension; every quote is a substring of MATERIAL_CONTENT.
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
# helpers
# --------------------------------------------------------------------------


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}@example.com"


def _seed_user(session, prefix: str = "persona") -> User:
    user = User(email=_email(prefix))
    session.add(user)
    session.flush()
    return user


def _seed_event(
    session,
    user: User,
    *,
    content: str = MATERIAL_CONTENT,
    status: str = "ready",
    deleted: bool = False,
    sender: str = "张三",
) -> Event:
    source = DataSource(user_id=user.id, kind="generic_text", label="test")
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
        deleted_at=datetime.now(timezone.utc) if deleted else None,
    )
    session.add(event)
    session.flush()
    return event


def _respond(system: str, user: str, claims=None, conflicts=None) -> str:
    """The JSON a fake model returns for one prompt."""
    claims = DEFAULT_CLAIMS if claims is None else claims
    conflicts = [] if conflicts is None else conflicts
    if "矛盾检测器" in system:
        return json.dumps({"conflicts": conflicts}, ensure_ascii=False)
    for dimension in DIMENSIONS:
        if f"维度：{dimension}" in user:
            return json.dumps(
                {"claims": claims.get(dimension, [])}, ensure_ascii=False
            )
    return json.dumps({"claims": []})


class FakeLLM:
    """A mem-persona ``LLMClient`` that answers with canned JSON."""

    def __init__(self, claims=None, conflicts=None):
        self.claims = claims
        self.conflicts = conflicts
        self.calls: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.calls.append((system, user))
        return _respond(system, user, self.claims, self.conflicts)


class ExplodingLLM:
    def __init__(self):
        self.calls = 0

    def complete(self, system: str, user: str) -> str:
        self.calls += 1
        raise RuntimeError("model exploded")


def _count(session, model) -> int:
    return session.execute(select(func.count()).select_from(model)).scalar_one()


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def seeded_user(alembic_runner, session):
    """One committed user with three live ready events (the API minimum)."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    first = _seed_event(session, user)
    second = _seed_event(
        session, user, content="第二条材料，用来满足至少三条的要求。"
    )
    third = _seed_event(
        session, user, content="第三条材料，同样只是为了数量。"
    )
    session.commit()
    return SimpleNamespace(
        user_id=user.id,
        event_id=first.id,
        event_ids=[first.id, second.id, third.id],
    )


# --------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------


def test_persona_tables_have_created_at(alembic_runner):
    alembic_runner.upgrade("head")
    from app.db import engine

    inspector = inspect(engine)
    for table in (
        "persona_versions",
        "persona_claims",
        "persona_claim_evidence",
        "persona_conflicts",
    ):
        columns = {column["name"] for column in inspector.get_columns(table)}
        assert "created_at" in columns, table


def test_one_version_per_material(alembic_runner, session):
    """The fingerprint index is the idempotency guarantee at the DB level."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    session.add(
        PersonaVersion(
            user_id=user.id,
            version=1,
            status="building",
            material_fingerprint="abcd1234abcd1234",
            pipeline_version="test",
        )
    )
    session.flush()

    session.add(
        PersonaVersion(
            user_id=user.id,
            version=2,
            status="building",
            material_fingerprint="abcd1234abcd1234",
            pipeline_version="test",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_migration_round_trip(alembic_runner):
    from app.db import engine

    alembic_runner.upgrade("head")
    assert {
        "persona_versions",
        "persona_claims",
        "persona_claim_evidence",
        "persona_conflicts",
    } <= set(inspect(engine).get_table_names())

    alembic_runner.downgrade("0005")
    remaining = set(inspect(engine).get_table_names())
    assert "persona_versions" not in remaining
    assert "persona_claims" not in remaining
    assert "persona_claim_evidence" not in remaining
    assert "persona_conflicts" not in remaining
    assert "active_persona_version_id" not in {
        column["name"] for column in inspect(engine).get_columns("users")
    }

    alembic_runner.upgrade("head")
    assert "persona_versions" in set(inspect(engine).get_table_names())


def test_version_status_check_rejects_unknown_values(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    session.add(
        PersonaVersion(
            user_id=user.id,
            version=1,
            status="bogus",
            material_fingerprint="0000000000000000",
            pipeline_version="test",
        )
    )
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


# --------------------------------------------------------------------------
# requirement 3: soft-deleted events are not material
# --------------------------------------------------------------------------


def test_load_material_excludes_deleted_and_non_ready(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    live = _seed_event(session, user, content="live")
    _seed_event(session, user, content="deleted", deleted=True)
    _seed_event(session, user, content="received", status="received")
    session.commit()

    material = _load_material(session, user.id)

    assert [item.content for item in material] == ["live"]
    assert material[0].id == live.id


def test_deleted_events_excluded_from_material(alembic_runner, session):
    """A deleted event contributes neither material nor a claim."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user, deleted=True)
    session.commit()

    fake = FakeLLM()
    result = run_distill(session, user.id, gateway=fake)

    session.expire_all()
    version = session.get(PersonaVersion, result.version_id)
    assert version.material_count == 0
    assert version.status == "ready"
    assert _count(session, PersonaClaim) == 0
    assert fake.calls == []


def test_soft_deleted_quote_cannot_become_evidence(alembic_runner, session):
    """``build_resolver`` refuses a deleted event even if the caller passes it."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    deleted = _seed_event(session, user, content="秘密只在删除的消息里", deleted=True)
    session.commit()

    resolver = persona_store.build_resolver(
        [
            persona_store.MaterialEvent(
                id=deleted.id,
                sender=deleted.sender,
                content=deleted.content,
                happened_at=deleted.happened_at,
                deleted_at=deleted.deleted_at,
            )
        ]
    )
    assert resolver("秘密只在删除的消息里") is None


# --------------------------------------------------------------------------
# requirement 4: every claim needs evidence
# --------------------------------------------------------------------------


def test_claim_requires_evidence(alembic_runner, session):
    """A quote that only matches across two events is dropped, not written."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user, content="AAA")
    _seed_event(session, user, content="BBB")
    session.commit()

    # "AAB" is a substring of the whitespace-stripped blob ("AAABBB") but of
    # neither event on its own, so validate accepts it and the resolver drops
    # it. That is exactly the stitched-quote case requirement 4 names.
    stitched = {
        dimension: [
            {"text": f"结论-{dimension}", "evidence_level": "verbatim", "quote": "AAB"}
        ]
        for dimension in DIMENSIONS
    }
    result = run_distill(session, user.id, gateway=FakeLLM(claims=stitched))

    session.expire_all()
    assert result.created is True
    assert _count(session, PersonaClaim) == 0
    assert _count(session, PersonaClaimEvidence) == 0


def test_one_claim_text_is_stored_in_only_one_dimension(alembic_runner, session):
    """The four passes are independent; the same sentence must not be stored 4x."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user, content="这个账要会算，别糊里糊涂。")
    _seed_event(session, user, content="周末我喜欢去爬山。")
    session.commit()

    same = "这个账要会算"
    claims = {
        dimension: [
            {
                "text": same,
                "evidence_level": "verbatim",
                "quote": "这个账要会算，别糊里糊涂。",
            }
        ]
        for dimension in DIMENSIONS
    }
    result = run_distill(session, user.id, gateway=FakeLLM(claims=claims))

    session.expire_all()
    rows = session.execute(
        select(PersonaClaim).where(PersonaClaim.version_id == result.version_id)
    ).scalars().all()
    # personality outranks every other dimension, so it is the one that keeps it.
    assert [row.dimension for row in rows] == ["personality"]


def test_resolvable_claim_is_written_with_its_event(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    event = _seed_event(session, user, content="AAB 与真实内容")
    _seed_event(session, user, content="BBB")
    session.commit()

    claims = {
        "memory": [
            {"text": "真实结论", "evidence_level": "verbatim", "quote": "AAB"}
        ]
    }
    result = run_distill(session, user.id, gateway=FakeLLM(claims=claims))

    claim = session.execute(
        select(PersonaClaim).where(PersonaClaim.version_id == result.version_id)
    ).scalars().one()
    assert claim.text == "真实结论"
    evidence = session.execute(
        select(PersonaClaimEvidence).where(
            PersonaClaimEvidence.claim_id == claim.id
        )
    ).scalars().one()
    assert evidence.event_id == event.id


# --------------------------------------------------------------------------
# requirement 1: no transaction across model calls
# --------------------------------------------------------------------------


def test_distill_does_not_hold_long_transaction(alembic_runner, session):
    """While the model works, the session has no transaction and the
    ``building`` row is already committed and visible elsewhere."""
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()
    user_id = user.id

    in_transaction: list[bool] = []
    observed_status: list[str | None] = []

    class ObservingLLM(FakeLLM):
        def complete(self, system: str, user_prompt: str) -> str:
            from app.db import SessionLocal

            in_transaction.append(session.in_transaction())
            with SessionLocal() as other:
                other.execute(text("SET LOCAL statement_timeout = '2s'"))
                row = other.execute(
                    select(PersonaVersion).where(
                        PersonaVersion.user_id == user_id
                    )
                ).scalar_one_or_none()
                observed_status.append(None if row is None else row.status)
                # An unrelated write must not block on the distillation.
                other.add(User(email=_email("during-model-call")))
                other.commit()
            return super().complete(system, user_prompt)

    result = run_distill(session, user_id, gateway=ObservingLLM())

    assert result.created is True
    assert in_transaction and not any(in_transaction)
    assert observed_status and set(observed_status) == {"building"}
    assert session.in_transaction() is False


def test_lost_lease_aborts_before_writing_claims(
    alembic_runner, session, monkeypatch
):
    """If the lease is re-claimed mid-build, stop before ``_mark_ready``."""
    from app.super_agent.workflows import distill_persona
    from app.tasks import claim

    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    task, _fingerprint = _persona_task_for(session, user.id)
    # Act as if claim_next had recorded the owner on the instance.
    task.claimed_by = "worker-1"
    session.commit()

    fake = FakeLLM()
    renewals = {"n": 0}

    def flaky_renew(session_, task_, lease_seconds=claim.DEFAULT_LEASE_SECONDS):
        renewals["n"] += 1
        return renewals["n"] < 3

    monkeypatch.setattr(claim, "renew_lease", flaky_renew)

    with pytest.raises(distill_persona.LeaseLost):
        run_distill(session, user.id, gateway=fake, task=task)

    assert renewals["n"] == 3  # heartbeat before each model call
    assert len(fake.calls) == 2  # aborted before the third dimension
    assert session.in_transaction() is False

    session.expire_all()
    version = session.execute(
        select(PersonaVersion).where(PersonaVersion.user_id == user.id)
    ).scalar_one()
    assert version.status == "building"  # not failed
    assert version.error is None
    assert _count(session, PersonaClaim) == 0


# --------------------------------------------------------------------------
# requirement 2: fingerprint idempotency
# --------------------------------------------------------------------------


def test_same_material_fingerprint_returns_existing(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    fake = FakeLLM()
    first = run_distill(session, user.id, gateway=fake)
    calls_after_first = len(fake.calls)

    second = run_distill(session, user.id, gateway=fake)

    assert first.created is True
    assert second.created is False
    assert second.version_id == first.version_id
    assert second.version == first.version
    assert len(fake.calls) == calls_after_first  # no second model run
    assert _count(session, PersonaVersion) == 1
    assert _count(session, PersonaClaim) == len(DIMENSIONS)


def _persona_task_for(session, user_id: int, suffix: str = ""):
    from app.tasks import create, idempotency

    event_ids = list(
        session.execute(
            select(Event.id).where(
                Event.user_id == user_id,
                Event.status == "ready",
                Event.deleted_at.is_(None),
            )
        ).scalars()
    )
    fingerprint = persona_store.material_fingerprint(event_ids)
    task = create.create_task(
        session,
        "persona_distillation",
        idempotency.persona_distill(user_id, fingerprint) + suffix,
        {"user_id": user_id, "material_fingerprint": fingerprint},
    )
    session.flush()
    return task, fingerprint


def test_retried_task_resumes_its_own_building_version(
    alembic_runner, session, fake_generate
):
    """A crashed attempt leaves ``building``; the same task's retry rebuilds it."""
    from app.super_agent.workflows import distill_persona

    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    task, fingerprint = _persona_task_for(session, user.id)
    orphan = PersonaVersion(
        user_id=user.id,
        version=1,
        status="building",
        material_fingerprint=fingerprint,
        material_count=1,
        pipeline_version="test",
        build_task_id=task.id,
    )
    session.add(orphan)
    session.flush()
    orphan_id = orphan.id
    session.commit()

    outcome = distill_persona.run(session, task)

    session.expire_all()
    assert outcome.version_id == orphan_id
    assert session.get(PersonaVersion, orphan_id).status == "ready"
    assert _count(session, PersonaVersion) == 1


def test_another_task_cannot_hijack_a_building_version(
    alembic_runner, session, fake_generate
):
    """A different task with the same fingerprint leaves an in-flight build be."""
    from app.super_agent.workflows import distill_persona

    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    owner_task, fingerprint = _persona_task_for(session, user.id)
    other_task, other_fingerprint = _persona_task_for(session, user.id, ":manual")
    assert other_fingerprint == fingerprint

    building = PersonaVersion(
        user_id=user.id,
        version=1,
        status="building",
        material_fingerprint=fingerprint,
        material_count=1,
        pipeline_version="test",
        build_task_id=owner_task.id,
    )
    session.add(building)
    session.flush()
    building_id = building.id
    session.commit()

    outcome = distill_persona.run(session, other_task)

    session.expire_all()
    assert outcome.created is False
    assert session.get(PersonaVersion, building_id).status == "building"
    assert _count(session, PersonaVersion) == 1
    assert _count(session, PersonaClaim) == 0


def test_fingerprint_is_sha256_of_sorted_ids():
    assert persona_store.material_fingerprint([3, 1, 2]) == (
        persona_store.material_fingerprint([1, 2, 3])
    )
    assert len(persona_store.material_fingerprint([1, 2, 3])) == 16
    import hashlib

    expected = hashlib.sha256(b"1,2,3").hexdigest()[:16]
    assert persona_store.material_fingerprint([3, 2, 1]) == expected


def test_new_material_creates_next_version(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    first = run_distill(session, user.id, gateway=FakeLLM())
    _seed_event(session, user, content="又加了一条新材料。")
    session.commit()

    second = run_distill(session, user.id, gateway=FakeLLM())

    assert first.created is True
    assert second.created is True
    assert second.version_id != first.version_id
    assert second.version == first.version + 1
    assert second.version == 2


# --------------------------------------------------------------------------
# requirement 5: immutable versions, failure leaves active untouched
# --------------------------------------------------------------------------


def test_failed_distillation_marks_version_failed_and_keeps_active(
    alembic_runner, session
):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    good = run_distill(session, user.id, gateway=FakeLLM())
    user.active_persona_version_id = good.version_id
    session.commit()

    # New material → new fingerprint → a new build that fails.
    _seed_event(session, user, content="新的材料让指纹变化。")
    session.commit()

    with pytest.raises(RuntimeError):
        run_distill(session, user.id, gateway=ExplodingLLM())

    session.expire_all()
    failed = session.execute(
        select(PersonaVersion).where(PersonaVersion.version == 2)
    ).scalar_one()
    assert failed.status == "failed"
    assert failed.error
    assert session.get(User, user.id).active_persona_version_id == good.version_id

    # Retrying the same material reuses the failed row: no duplicate version.
    retried = run_distill(session, user.id, gateway=FakeLLM())
    session.expire_all()
    assert retried.version_id == failed.id
    assert retried.version == 2
    assert session.get(PersonaVersion, failed.id).status == "ready"
    assert _count(session, PersonaVersion) == 2
    assert session.get(User, user.id).active_persona_version_id == good.version_id


def test_conflicts_are_saved_when_both_claims_survive(alembic_runner, session):
    alembic_runner.upgrade("head")
    user = _seed_user(session)
    _seed_event(session, user)
    session.commit()

    claims = {
        "procedure": [
            {"text": "甲", "evidence_level": "verbatim", "quote": "我喜欢周末去爬山"}
        ],
        "interaction": [
            {"text": "乙", "evidence_level": "impression", "quote": "尤其是早上"}
        ],
    }
    conflicts = [{"a": "甲", "b": "乙", "note": "互相矛盾"}]
    result = run_distill(
        session, user.id, gateway=FakeLLM(claims=claims, conflicts=conflicts)
    )

    rows = session.execute(
        select(PersonaConflict).where(
            PersonaConflict.version_id == result.version_id
        )
    ).scalars().all()
    assert len(rows) == 1
    assert (rows[0].a, rows[0].b, rows[0].note) == ("甲", "乙", "互相矛盾")


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


@pytest.fixture
def fake_generate(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake(system: str, user: str, **kwargs) -> model_gateway.ModelResult:
        calls.append((system, user))
        return model_gateway.ModelResult(
            content=_respond(system, user),
            provider="fake",
            model="fake",
            input_tokens=1,
            output_tokens=1,
        )

    monkeypatch.setattr(model_gateway, "generate", fake)
    return calls


def _enqueue(client, user_id: int):
    return client.post("/api/persona/distill", json={"user_id": user_id})


def _run_one_task() -> bool:
    """Run the real worker loop body once (claim → handler → finish)."""
    from app import worker
    from app.db import SessionLocal

    with SessionLocal() as session:
        return worker.process_one(session, "test-worker")


def _versions(user_id: int) -> list[PersonaVersion]:
    from app.db import SessionLocal

    with SessionLocal() as session:
        return list(
            session.execute(
                select(PersonaVersion)
                .where(PersonaVersion.user_id == user_id)
                .order_by(PersonaVersion.version)
            ).scalars()
        )


def test_api_distill_enqueues_a_task_without_calling_the_model(
    client, seeded_user, fake_generate
):
    response = _enqueue(client, seeded_user.user_id)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["task_id"]
    assert body["version_id"] is None  # no version row exists yet
    assert body["material_count"] == 3
    assert fake_generate == []  # the route did no model work

    from app.db import SessionLocal

    with SessionLocal() as session:
        task = session.get(Task, body["task_id"])
        assert task is not None
        assert task.task_type == "persona_distillation"
        assert (
            task.payload["material_fingerprint"]
            == body["material_fingerprint"]
        )


def test_api_distill_twice_unchanged_yields_one_task(
    client, seeded_user, fake_generate
):
    first = _enqueue(client, seeded_user.user_id)
    second = _enqueue(client, seeded_user.user_id)
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert _count(session, Task) == 1


def test_api_distill_rejects_fewer_than_three_materials(
    client, seeded_user, fake_generate
):
    from app.db import SessionLocal

    with SessionLocal() as session:
        thin = _seed_user(session, "thin")
        _seed_event(session, thin)
        _seed_event(session, thin, content="第二条，仍然不够。")
        session.commit()
        thin_id = thin.id

    response = _enqueue(client, thin_id)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "2" in detail and "3" in detail

    with SessionLocal() as session:
        assert _count(session, Task) == 0


def test_api_distill_unknown_user_is_404(client, fake_generate):
    response = client.post("/api/persona/distill", json={"user_id": 999999})
    assert response.status_code == 404


def test_api_reenqueues_after_a_permanently_failed_task(
    client, seeded_user, fake_generate
):
    """A dead task must not brick the fingerprint: the next click retries."""
    first = _enqueue(client, seeded_user.user_id).json()

    from app.db import SessionLocal

    with SessionLocal() as session:
        task = session.get(Task, first["task_id"])
        task.status = "failed"
        task.error = "permanent model contract error"
        session.commit()

    second = _enqueue(client, seeded_user.user_id)
    assert second.status_code == 202
    body = second.json()
    assert body["task_id"] != first["task_id"]

    with SessionLocal() as session:
        task = session.get(Task, body["task_id"])
        assert task.idempotency_key.endswith(":retry-1")
        assert task.status == "queued"

    # The retry really produces the (reused) ready version.
    assert _run_one_task() is True
    versions = _versions(seeded_user.user_id)
    assert len(versions) == 1
    assert versions[0].status == "ready"


def test_rate_limit_during_build_leaves_version_building(
    client, seeded_user, fake_generate, monkeypatch
):
    """A 429 parks the task; the version must not look failed while waiting."""
    enqueued = _enqueue(client, seeded_user.user_id).json()

    from app import model_gateway

    def limited(system: str, user: str, **kwargs):
        raise model_gateway.RateLimited(30)

    monkeypatch.setattr(model_gateway, "generate", limited)

    assert _run_one_task() is True

    from app.db import SessionLocal

    with SessionLocal() as session:
        task = session.get(Task, enqueued["task_id"])
        assert task.status == "retrying"
        assert task.rate_limited_until is not None

        version = session.execute(
            select(PersonaVersion).where(
                PersonaVersion.user_id == seeded_user.user_id
            )
        ).scalar_one()
        assert version.status == "building"  # not failed
        assert version.error is None
        assert _count(session, PersonaClaim) == 0


def test_worker_run_produces_a_ready_version(
    client, seeded_user, fake_generate
):
    enqueued = _enqueue(client, seeded_user.user_id).json()
    assert _run_one_task() is True

    versions = _versions(seeded_user.user_id)
    assert len(versions) == 1
    assert versions[0].status == "ready"
    assert versions[0].material_count == 3

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert session.get(Task, enqueued["task_id"]).status == "succeeded"
        claims = session.execute(
            select(func.count())
            .select_from(PersonaClaim)
            .where(PersonaClaim.version_id == versions[0].id)
        ).scalar_one()
        assert claims == len(DIMENSIONS)


def test_second_run_same_fingerprint_creates_no_second_version(
    client, seeded_user, fake_generate
):
    enqueued = _enqueue(client, seeded_user.user_id).json()
    assert _run_one_task() is True
    assert len(_versions(seeded_user.user_id)) == 1

    # A duplicate delivery under a different key but the same fingerprint:
    # the workflow must return the existing version, not build another.
    from app.db import SessionLocal
    from app.tasks import create

    with SessionLocal() as session:
        task = create.create_task(
            session,
            "persona_distillation",
            f"persona-distill:{seeded_user.user_id}:"
            f"{enqueued['material_fingerprint']}:manual",
            {
                "user_id": seeded_user.user_id,
                "material_fingerprint": enqueued["material_fingerprint"],
            },
        )
        session.commit()
        assert task.id != enqueued["task_id"]

    assert _run_one_task() is True
    assert len(_versions(seeded_user.user_id)) == 1


def test_api_versions_are_user_scoped(client, seeded_user, fake_generate):
    _enqueue(client, seeded_user.user_id)
    assert _run_one_task() is True
    version_id = _versions(seeded_user.user_id)[0].id

    own = client.get(
        "/api/persona/versions", params={"user_id": seeded_user.user_id}
    )
    assert own.status_code == 200
    assert [item["id"] for item in own.json()] == [version_id]
    assert own.json()[0]["active"] is False

    other = client.get("/api/persona/versions", params={"user_id": 999999})
    assert other.status_code == 200
    assert other.json() == []

    assert client.get("/api/persona/versions").status_code == 422


def test_api_version_detail_includes_claims_and_evidence(
    client, seeded_user, fake_generate
):
    _enqueue(client, seeded_user.user_id)
    assert _run_one_task() is True
    version_id = _versions(seeded_user.user_id)[0].id

    response = client.get(
        f"/api/persona/versions/{version_id}",
        params={"user_id": seeded_user.user_id},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert len(body["claims"]) == len(DIMENSIONS)
    for claim in body["claims"]:
        assert claim["dimension"] in DIMENSIONS
        assert claim["evidence_event_ids"] == [seeded_user.event_id]

    # A version owned by someone else is indistinguishable from missing.
    assert (
        client.get(
            f"/api/persona/versions/{version_id}",
            params={"user_id": 999999},
        ).status_code
        == 404
    )


def test_api_activate_ready_version(client, seeded_user, fake_generate):
    _enqueue(client, seeded_user.user_id)
    assert _run_one_task() is True
    version_id = _versions(seeded_user.user_id)[0].id

    response = client.post(
        f"/api/persona/versions/{version_id}/activate",
        json={"user_id": seeded_user.user_id},
    )
    assert response.status_code == 200, response.text
    assert response.json()["active_persona_version_id"] == version_id

    listed = client.get(
        "/api/persona/versions", params={"user_id": seeded_user.user_id}
    ).json()
    assert listed[0]["active"] is True

    from app.db import SessionLocal

    with SessionLocal() as session:
        assert (
            session.get(User, seeded_user.user_id).active_persona_version_id
            == version_id
        )


@pytest.mark.parametrize("status", ["building", "failed"])
def test_api_cannot_activate_unready_version(
    client, seeded_user, fake_generate, status
):
    from app.db import SessionLocal

    with SessionLocal() as session:
        version = PersonaVersion(
            user_id=seeded_user.user_id,
            version=1,
            status=status,
            material_fingerprint="ffffffffffffffff",
            pipeline_version="test",
        )
        session.add(version)
        session.commit()
        version_id = version.id
        # Give the user a known-good active version to prove it is untouched.
        ready = PersonaVersion(
            user_id=seeded_user.user_id,
            version=2,
            status="ready",
            material_fingerprint="eeeeeeeeeeeeeeee",
            pipeline_version="test",
        )
        session.add(ready)
        session.flush()
        session.get(User, seeded_user.user_id).active_persona_version_id = ready.id
        session.commit()
        ready_id = ready.id

    response = client.post(
        f"/api/persona/versions/{version_id}/activate",
        json={"user_id": seeded_user.user_id},
    )
    assert response.status_code == 409

    with SessionLocal() as session:
        assert (
            session.get(User, seeded_user.user_id).active_persona_version_id
            == ready_id
        )


def test_api_cannot_activate_another_users_version(
    client, seeded_user, fake_generate
):
    _enqueue(client, seeded_user.user_id)
    assert _run_one_task() is True
    version_id = _versions(seeded_user.user_id)[0].id

    from app.db import SessionLocal

    with SessionLocal() as session:
        other = User(email=_email("other"))
        session.add(other)
        session.commit()
        other_id = other.id

    response = client.post(
        f"/api/persona/versions/{version_id}/activate",
        json={"user_id": other_id},
    )
    assert response.status_code == 404
