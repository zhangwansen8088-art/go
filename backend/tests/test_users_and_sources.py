"""Gap task: the two bootstrap endpoints.

A fresh deployment had no way to produce the ``user_id`` the frontend asks
for, nor the data source an import needs. These tests pin the minimal CRUD:

* ``POST /api/users`` creates a user; a duplicate email is ``409`` (never a
  ``500`` from the unique index).
* ``POST /api/data-sources`` creates an active source for an existing user; an
  unknown ``user_id`` is ``404`` and nothing is written.
"""

import uuid

import pytest
from sqlalchemy import func, select


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _email() -> str:
    return f"user-{uuid.uuid4().hex}@example.com"


def test_create_user_returns_id_and_email(client):
    email = _email()

    response = client.post("/api/users", json={"email": email})

    assert response.status_code == 201
    body = response.json()
    assert body["email"] == email
    assert isinstance(body["id"], int)

    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        row = session.get(User, body["id"])
        assert row is not None
        assert row.email == email
        assert row.created_at is not None


def test_duplicate_email_is_409_not_500(client):
    email = _email()
    first = client.post("/api/users", json={"email": email})
    assert first.status_code == 201

    second = client.post("/api/users", json={"email": email})
    assert second.status_code == 409

    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        count = session.execute(
            select(func.count()).select_from(User).where(User.email == email)
        ).scalar_one()
    assert count == 1


def test_empty_email_is_rejected(client):
    assert client.post("/api/users", json={"email": "   "}).status_code == 422

    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        assert session.execute(select(func.count()).select_from(User)).scalar_one() == 0


def test_create_data_source_for_existing_user(client):
    user = client.post("/api/users", json={"email": _email()}).json()

    response = client.post(
        "/api/data-sources",
        json={"user_id": user["id"], "kind": "wechat_export", "label": "first import"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["kind"] == "wechat_export"
    assert body["label"] == "first import"
    assert isinstance(body["id"], int)

    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        row = session.get(DataSource, body["id"])
        assert row is not None
        assert row.user_id == user["id"]
        assert row.revoked_at is None
        assert row.created_at is not None


def test_data_source_unknown_user_is_404(client):
    response = client.post(
        "/api/data-sources",
        json={"user_id": 999999, "kind": "wechat_export", "label": "ghost"},
    )
    assert response.status_code == 404

    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        assert (
            session.execute(select(func.count()).select_from(DataSource)).scalar_one()
            == 0
        )
