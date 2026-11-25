"""Listing a user's data sources with their event counts."""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed() -> dict[str, int]:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"src-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        active = DataSource(user_id=user.id, kind="import", label="微信导出")
        revoked = DataSource(user_id=user.id, kind="telegram", label="电报")
        session.add_all([active, revoked])
        session.flush()
        revoked.revoked_at = datetime.now(timezone.utc)
        session.add(
            Event(
                user_id=user.id,
                source_id=active.id,
                sender="甲",
                content="一条消息",
                external_id=f"ext-{uuid.uuid4().hex}",
                happened_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        return {"user": user.id, "active": active.id, "revoked": revoked.id}


def test_lists_sources_with_counts_and_revoked_flag(client):
    seeded = _seed()

    response = client.get(f"/api/data-sources?user_id={seeded['user']}")
    assert response.status_code == 200
    rows = {row["id"]: row for row in response.json()}

    assert rows[seeded["active"]]["label"] == "微信导出"
    assert rows[seeded["active"]]["event_count"] == 1
    assert rows[seeded["active"]]["revoked"] is False
    assert rows[seeded["revoked"]]["event_count"] == 0
    assert rows[seeded["revoked"]]["revoked"] is True


def test_never_lists_another_accounts_sources(client):
    mine = _seed()
    theirs = _seed()

    rows = client.get(f"/api/data-sources?user_id={mine['user']}").json()

    ids = {row["id"] for row in rows}
    assert mine["active"] in ids
    assert theirs["active"] not in ids
