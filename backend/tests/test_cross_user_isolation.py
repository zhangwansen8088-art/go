"""Every list route scoped by user_id must hide the other account's rows.

The suite already proves this for events, memories, data sources, exports and
account deletion one file at a time; this walks the whole table so a new
scoped route cannot ship without the same property.
"""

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


def _seed_account() -> dict[str, int | str]:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.persona import PersonaVersion
    from app.models.source import DataSource
    from app.models.user import User

    tag = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        user = User(email=f"iso-{tag}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="import", label=f"src-{tag}")
        session.add(source)
        session.flush()
        event = Event(
            user_id=user.id,
            source_id=source.id,
            sender=f"sender-{tag}",
            content=f"secret-{tag}",
            external_id=f"ext-{tag}",
            happened_at=now,
        )
        session.add(event)
        version = PersonaVersion(
            user_id=user.id,
            version=1,
            status="ready",
            material_fingerprint=f"fp-{tag}",
            pipeline_version="v",
        )
        session.add(version)
        session.commit()
        return {
            "user": user.id,
            "event": event.id,
            "version": version.id,
            "tag": tag,
        }


def _body(response) -> str:
    return response.text


def test_scoped_list_routes_never_return_the_other_account(client):
    a = _seed_account()
    b = _seed_account()

    # Each route is queried as A; B's tag must not appear in the payload.
    routes = [
        "/api/events?user_id={u}",
        "/api/conversations?user_id={u}",
        "/api/data-sources?user_id={u}",
        "/api/memories?user_id={u}",
        "/api/memories/archived?user_id={u}",
        "/api/memories/proposals?user_id={u}",
        "/api/persona/versions?user_id={u}",
    ]
    for template in routes:
        response = client.get(template.format(u=a["user"]))
        assert response.status_code == 200, template
        assert str(b["tag"]) not in _body(response), template

    # Detail routes: B's ids resolved as A are failures, never data.
    detail_routes = [
        "/api/events/{i}?user_id={u}",
        "/api/events/{i}/replies?user_id={u}",
        "/api/persona/versions/{i}?user_id={u}",
    ]
    for template in detail_routes:
        if "versions" in template:
            path = template.format(i=b["version"], u=a["user"])
        else:
            path = template.format(i=b["event"], u=a["user"])
        response = client.get(path)
        assert response.status_code in (403, 404), (path, response.status_code)
        assert str(b["tag"]) not in _body(response), path
