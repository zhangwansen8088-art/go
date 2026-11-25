"""Search and date filters on the event list."""

import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

import pytest


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _seed(contents: list[tuple[str, str, int]]) -> int:
    """``(sender, content, days_ago)`` rows for one user; returns its id."""
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource
    from app.models.user import User

    now = datetime.now(timezone.utc)
    with SessionLocal() as session:
        user = User(email=f"search-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.flush()
        source = DataSource(user_id=user.id, kind="import", label="搜索测试")
        session.add(source)
        session.flush()
        for sender, content, days_ago in contents:
            session.add(
                Event(
                    user_id=user.id,
                    source_id=source.id,
                    sender=sender,
                    content=content,
                    external_id=f"ext-{uuid.uuid4().hex}",
                    happened_at=now - timedelta(days=days_ago),
                )
            )
        session.commit()
        return user.id


def _search(client, user_id: int, **params) -> list[str]:
    query = f"/api/events?user_id={user_id}"
    for key, value in params.items():
        query += f"&{key}={quote_plus(str(value))}"
    response = client.get(query)
    assert response.status_code == 200
    return [row["content"] for row in response.json()]


def test_search_matches_content_substring(client):
    user_id = _seed(
        [("甲", "周末去爬山了", 0), ("乙", "今天加班到十点", 0), ("丙", "预约了牙医", 1)]
    )

    assert _search(client, user_id, q="爬山") == ["周末去爬山了"]


def test_search_also_matches_the_sender(client):
    user_id = _seed([("王小二", "吃饭", 0), ("李四", "睡觉", 0)])

    assert _search(client, user_id, q="王小二") == ["吃饭"]


def test_search_treats_wildcards_literally(client):
    user_id = _seed([("甲", "折扣 100% 到手", 0), ("乙", "普通消息", 0)])

    # A bare "%" would match everything if it reached SQL as a wildcard.
    assert _search(client, user_id, q="%") == ["折扣 100% 到手"]
    assert _search(client, user_id, q="_") == []


def test_since_and_until_limit_by_happened_at(client):
    user_id = _seed([("甲", "今天", 0), ("甲", "五天前", 5), ("甲", "四十天前", 40)])

    recent = _search(client, user_id, days=7, q="")
    assert recent == ["今天", "五天前"]
    # Explicit instants work too.
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert _search(client, user_id, since=since) == ["今天"]
