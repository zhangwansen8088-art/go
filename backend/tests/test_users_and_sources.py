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


def test_duplicate_email_race_returns_409_and_leaves_session_usable(
    alembic_runner, monkeypatch
):
    """Force the pre-check to miss so the SAVEPOINT/IntegrityError path runs.

    Two sequential POSTs never reach that branch (the second hits the
    pre-check), so without this the savepoint claim would be untested. The
    named helper is patched to report "no existing user" while the row does
    exist, which is exactly the lost-race ordering.
    """
    alembic_runner.upgrade("head")
    from fastapi import HTTPException

    from app.api import users as users_api
    from app.db import SessionLocal
    from app.models.user import User

    email = _email()
    with SessionLocal() as seed:
        seed.add(User(email=email))
        seed.commit()

    monkeypatch.setattr(users_api, "_existing_user_id", lambda session, email: None)

    with SessionLocal() as session:
        with pytest.raises(HTTPException) as exc:
            users_api.create_user(users_api.CreateUserRequest(email=email), session)
        assert exc.value.status_code == 409

        # The savepoint confined the failure: this same session still works.
        # An ``add`` outside the savepoint (or a commit in the except) would
        # leave it broken here.
        assert (
            session.execute(
                select(func.count()).select_from(User).where(User.email == email)
            ).scalar_one()
            == 1
        )
        other = User(email=_email())
        session.add(other)
        session.commit()
        assert other.id is not None


def test_data_source_deleted_user_race_is_404_and_leaves_session_usable(
    alembic_runner, monkeypatch
):
    """The pre-check says the user exists but the foreign key disagrees."""
    alembic_runner.upgrade("head")
    from fastapi import HTTPException

    from app.api import data_sources as sources_api
    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    monkeypatch.setattr(sources_api, "_user_exists", lambda session, user_id: True)

    with SessionLocal() as session:
        with pytest.raises(HTTPException) as exc:
            sources_api.create_data_source(
                sources_api.CreateDataSourceRequest(
                    user_id=999999, kind="wechat_export", label="ghost"
                ),
                None,  # request: only the auth guard reads it, patched out here
                session,
            )
        assert exc.value.status_code == 404

        # The savepoint kept the session usable: a real insert still commits.
        user = User(email=_email())
        session.add(user)
        session.commit()
        assert user.id is not None
        assert (
            session.execute(select(func.count()).select_from(DataSource)).scalar_one()
            == 0
        )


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


def _make_user_and_source(client) -> tuple[dict, dict]:
    user = client.post("/api/users", json={"email": _email()}).json()
    source = client.post(
        "/api/data-sources",
        json={"user_id": user["id"], "kind": "wechat_export", "label": "导出"},
    ).json()
    return user, source


def _import(client, source_id: int):
    return client.post(
        "/api/events/import",
        files={"file": ("x.txt", b"anything", "text/plain")},
        data={"source_id": str(source_id)},
    )


def test_revoke_source_blocks_further_imports(client):
    """Criterion 9 through the API: revoke, then import is refused."""
    user, source = _make_user_and_source(client)
    assert _import(client, source["id"]).status_code != 403

    response = client.post(
        f"/api/data-sources/{source['id']}/revoke", json={"user_id": user["id"]}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == source["id"]
    assert body["revoked_at"]
    assert _import(client, source["id"]).status_code == 403


def test_revoke_is_idempotent(client):
    user, source = _make_user_and_source(client)
    first = client.post(
        f"/api/data-sources/{source['id']}/revoke", json={"user_id": user["id"]}
    ).json()
    second = client.post(
        f"/api/data-sources/{source['id']}/revoke", json={"user_id": user["id"]}
    )
    assert second.status_code == 200
    assert second.json()["revoked_at"] == first["revoked_at"]


def test_revoke_of_a_foreign_source_is_404_and_revokes_nothing(client):
    owner, source = _make_user_and_source(client)
    other = client.post("/api/users", json={"email": _email()}).json()

    response = client.post(
        f"/api/data-sources/{source['id']}/revoke", json={"user_id": other["id"]}
    )

    assert response.status_code == 404
    assert _import(client, source["id"]).status_code != 403


def test_revoke_unknown_source_is_404(client):
    user = client.post("/api/users", json={"email": _email()}).json()
    response = client.post(
        "/api/data-sources/999999/revoke", json={"user_id": user["id"]}
    )
    assert response.status_code == 404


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
