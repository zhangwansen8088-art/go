"""Deleting an account removes everything it owns, and nothing else."""

import uuid

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed_account(password: str = "correct horse") -> dict[str, int]:
    """One account holding a row in every table it owns."""
    from datetime import datetime, timezone

    from app import auth
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.event_analysis import EventAnalysis
    from app.models.memory import Memory
    from app.models.memory_proposal import MemoryProposal
    from app.models.model_call import ModelCall
    from app.models.persona import (
        PersonaClaim,
        PersonaClaimEvidence,
        PersonaConflict,
        PersonaVersion,
    )
    from app.models.reply_candidate import ReplyCandidate
    from app.models.reply_feedback import ReplyFeedback
    from app.models.source import DataSource
    from app.models.task import Outbox, Task
    from app.models.user import User

    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        user = User(
            email=f"del-{uuid.uuid4().hex}@example.com",
            password_hash=auth.hash_password(password),
        )
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="import", label="删除测试")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender="甲",
            content="要被一起删掉的消息",
            external_id=f"ext-{uuid.uuid4().hex}",
            happened_at=now,
        )
        session.add(event)
        session.flush()
        task = Task(
            task_type="event_analysis",
            idempotency_key=f"del-{uuid.uuid4().hex}",
            payload={"event_id": event.id},
        )
        session.add(task)
        session.flush()
        session.add(Outbox(task_id=task.id))
        session.add(
            EventAnalysis(
                event_id=event.id,
                task_id=task.id,
                summary="摘要",
                provider="p",
                model="m",
                pipeline_version="v",
            )
        )
        candidate = ReplyCandidate(
            event_id=event.id,
            request_id=f"req-{uuid.uuid4().hex}",
            content="候选回复",
            provider="p",
            model="m",
        )
        session.add(candidate)
        session.flush()
        session.add(
            ReplyFeedback(event_id=event.id, candidate_id=candidate.id, action="accepted")
        )
        proposal = MemoryProposal(
            user_id=user.id,
            content="一条记忆提案",
            source_event_ids=[event.id],
        )
        session.add(proposal)
        session.flush()
        session.add(
            Memory(
                user_id=user.id,
                proposal_id=proposal.id,
                content="一条已批准记忆",
                source_event_ids=[event.id],
                approved_at=now,
            )
        )
        version = PersonaVersion(
            user_id=user.id,
            version=1,
            status="ready",
            material_fingerprint=f"fp-{uuid.uuid4().hex}",
            pipeline_version="v",
        )
        session.add(version)
        session.flush()
        claim = PersonaClaim(
            version_id=version.id,
            dimension="personality",
            text="喜欢爬山",
            evidence_level="verbatim",
        )
        session.add(claim)
        session.flush()
        session.add(PersonaClaimEvidence(claim_id=claim.id, event_id=event.id))
        session.add(PersonaConflict(version_id=version.id, a="A", b="B"))
        session.add(
            ModelCall(
                user_id=user.id,
                task_type="event_analysis",
                provider="p",
                model="m",
            )
        )
        session.commit()
        return {
            "user": user.id,
            "task": task.id,
            "event": event.id,
        }


def _counts(user_id: int) -> dict[str, int]:
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.event_analysis import EventAnalysis
    from app.models.memory import Memory
    from app.models.memory_proposal import MemoryProposal
    from app.models.model_call import ModelCall
    from app.models.persona import (
        PersonaClaim,
        PersonaClaimEvidence,
        PersonaConflict,
        PersonaVersion,
    )
    from app.models.reply_candidate import ReplyCandidate
    from app.models.reply_feedback import ReplyFeedback
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        def one(stmt):
            return session.execute(stmt).scalar_one()

        version_ids = select(PersonaVersion.id).where(PersonaVersion.user_id == user_id)
        claim_ids = select(PersonaClaim.id).where(PersonaClaim.version_id.in_(version_ids))
        event_ids = select(Event.id).where(Event.user_id == user_id)
        return {
            "users": one(select(func.count()).select_from(User).where(User.id == user_id)),
            "sources": one(select(func.count()).select_from(DataSource).where(DataSource.user_id == user_id)),
            "events": one(select(func.count()).select_from(Event).where(Event.user_id == user_id)),
            "analyses": one(select(func.count()).select_from(EventAnalysis).where(EventAnalysis.event_id.in_(event_ids))),
            "candidates": one(select(func.count()).select_from(ReplyCandidate).where(ReplyCandidate.event_id.in_(event_ids))),
            "feedback": one(select(func.count()).select_from(ReplyFeedback).where(ReplyFeedback.event_id.in_(event_ids))),
            "proposals": one(select(func.count()).select_from(MemoryProposal).where(MemoryProposal.user_id == user_id)),
            "memories": one(select(func.count()).select_from(Memory).where(Memory.user_id == user_id)),
            "versions": one(select(func.count()).select_from(PersonaVersion).where(PersonaVersion.user_id == user_id)),
            "claims": one(select(func.count()).select_from(PersonaClaim).where(PersonaClaim.version_id.in_(version_ids))),
            "evidence": one(select(func.count()).select_from(PersonaClaimEvidence).where(PersonaClaimEvidence.claim_id.in_(claim_ids))),
            "conflicts": one(select(func.count()).select_from(PersonaConflict).where(PersonaConflict.version_id.in_(version_ids))),
            "model_calls": one(select(func.count()).select_from(ModelCall).where(ModelCall.user_id == user_id)),
        }


def test_delete_removes_every_row_the_account_owns(client):
    seeded = _seed_account()
    before = _counts(seeded["user"])
    assert all(value >= 1 for value in before.values())

    response = client.request(
        "DELETE",
        f"/api/users/me?user_id={seeded['user']}",
        json={"password": "correct horse"},
    )
    assert response.status_code == 200

    after = _counts(seeded["user"])
    assert all(value == 0 for value in after.values()), after


def test_delete_leaves_another_account_untouched(client):
    mine = _seed_account()
    theirs = _seed_account()

    response = client.request(
        "DELETE", f"/api/users/me?user_id={mine['user']}", json={"password": "correct horse"}
    )
    assert response.status_code == 200

    assert all(value >= 1 for value in _counts(theirs["user"]).values())


def test_wrong_password_deletes_nothing(client):
    seeded = _seed_account()

    response = client.request(
        "DELETE", f"/api/users/me?user_id={seeded['user']}", json={"password": "nope"}
    )
    assert response.status_code == 401
    assert _counts(seeded["user"])["users"] == 1
