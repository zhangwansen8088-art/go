"""Task 2: text export import + idempotent dedupe.

Database-backed tests reuse the real-PostgreSQL fixtures from conftest:
the schema is created by Alembic (``alembic_runner``) and the app is
imported lazily after ``DATABASE_URL`` is set.
"""

import hashlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

GENERIC_BODY = "[2024-01-01 10:00] 张三: 你好\n"

WECHAT_BODY = (
    "2024-01-02 09:00:00 李四\n"
    "第一行\n"
    "第二行\n"
    "\n"
    "2024-01-02 09:01:00 王五\n"
    "单行消息\n"
)


@pytest.fixture
def client(alembic_runner):
    alembic_runner.upgrade("head")
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _make_source(email: str, revoked: bool = False) -> SimpleNamespace:
    from app.db import SessionLocal
    from app.models.source import DataSource
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=email)
        session.add(user)
        session.flush()
        source = DataSource(
            user_id=user.id,
            kind="generic_text",
            label="test",
            revoked_at=datetime.now(timezone.utc) if revoked else None,
        )
        session.add(source)
        session.commit()
        return SimpleNamespace(id=source.id, user_id=source.user_id)


@pytest.fixture
def source(client):
    return _make_source("import@example.com")


@pytest.fixture
def revoked_source(client):
    return _make_source("revoked@example.com", revoked=True)


def _post(client, body: str, source_id: int):
    return client.post(
        "/api/events/import",
        files={"file": body},
        data={"source_id": source_id},
    )


def test_reimport_same_file_is_idempotent(client, source):
    body = GENERIC_BODY
    first = _post(client, body, source.id)
    second = _post(client, body, source.id)
    assert first.status_code == 200
    assert first.json()["imported"] == 1
    assert second.json()["imported"] == 0
    assert second.json()["skipped"] == 1


def test_oversize_file_is_rejected(client, source):
    big = "x" * (6 * 1024 * 1024)
    resp = _post(client, big, source.id)
    assert resp.status_code == 413


def test_revoked_source_rejects_import(client, revoked_source):
    resp = _post(client, GENERIC_BODY, revoked_source.id)
    assert resp.status_code == 403


def test_unknown_source_is_404(client, source):
    resp = _post(client, GENERIC_BODY, source.id + 1000)
    assert resp.status_code == 404
    assert resp.json()["detail"] == "source not found"


def test_import_stores_events_for_the_source_user(client, source):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.event import Event

    resp = _post(client, GENERIC_BODY, source.id)
    assert resp.json() == {"imported": 1, "skipped": 0}

    with SessionLocal() as session:
        event = session.execute(select(Event)).scalar_one()

    assert event.user_id == source.user_id
    assert event.source_id == source.id
    assert event.sender == "张三"
    assert event.content == "你好"
    assert event.status == "received"
    assert event.deleted_at is None
    assert event.happened_at == datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc)

    expected = hashlib.sha256(
        f"{event.happened_at.isoformat()}|张三|你好".encode("utf-8")
    ).hexdigest()[:32]
    assert event.external_id == expected


def test_wechat_multiline_format_is_parsed(client, source):
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.event import Event

    resp = _post(client, WECHAT_BODY, source.id)
    assert resp.json() == {"imported": 2, "skipped": 0}

    with SessionLocal() as session:
        events = session.execute(
            select(Event).order_by(Event.happened_at)
        ).scalars().all()

    assert [e.sender for e in events] == ["李四", "王五"]
    assert events[0].content == "第一行\n第二行"
    assert events[1].content == "单行消息"


def test_duplicate_line_inside_one_file_counts_as_skipped(client, source):
    body = GENERIC_BODY + GENERIC_BODY
    resp = _post(client, body, source.id)
    assert resp.json() == {"imported": 1, "skipped": 1}


def test_bracketed_line_inside_wechat_body_stays_in_one_event(client, source):
    """Regression: the format is decided per file, so a `[ts] sender: text`
    line pasted inside a WeChat message is body text, not a new event."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.event import Event

    body = (
        "2024-01-02 09:00:00 李四\n"
        "你看这段:\n"
        "[2024-01-01 10:00] 张三: 你好\n"
        "就这样\n"
    )
    resp = _post(client, body, source.id)
    assert resp.json() == {"imported": 1, "skipped": 0}

    with SessionLocal() as session:
        event = session.execute(select(Event)).scalar_one()

    assert event.sender == "李四"
    assert event.content == "你看这段:\n[2024-01-01 10:00] 张三: 你好\n就这样"


def test_blank_lines_inside_wechat_body_match_mem_persona(client, source):
    """mem-persona drops blank lines before joining a body; the hash must
    diverge identically on both sides, so we pin the same behaviour."""
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models.event import Event

    body = "2024-01-02 09:00:00 李四\n第一行\n\n第二行\n"
    resp = _post(client, body, source.id)
    assert resp.json() == {"imported": 1, "skipped": 0}

    with SessionLocal() as session:
        event = session.execute(select(Event)).scalar_one()

    assert event.content == "第一行\n第二行"


def test_concurrent_race_fallback_reports_exact_counts(client, source, monkeypatch):
    """Force the IntegrityError -> per-row-savepoint branch: pre-insert one
    row, make the pre-filter SELECT see nothing, then import both rows."""
    from app.api import events as events_api
    from app.db import SessionLocal
    from app.imports.text_export import parse_text
    from app.models.event import Event

    body = "[2024-01-01 10:00] 张三: 你好\n[2024-01-01 10:01] 李四: 在吗\n"
    first = parse_text(body, source.id)[0]
    with SessionLocal() as session:
        session.add(
            Event(
                user_id=source.user_id,
                source_id=source.id,
                external_id=first.external_id,
                happened_at=first.happened_at,
                sender=first.sender,
                content=first.content,
            )
        )
        session.commit()

    monkeypatch.setattr(
        events_api, "_existing_external_ids", lambda *args, **kwargs: set()
    )
    resp = _post(client, body, source.id)
    assert resp.json() == {"imported": 1, "skipped": 1}

    # The rolled-back session must not poison later requests.
    monkeypatch.undo()
    again = _post(client, body, source.id)
    assert again.json() == {"imported": 0, "skipped": 2}


def test_unrecognized_file_is_422_not_a_silent_empty_import(client, source):
    """A preamble line routes the file to the generic parser; when nothing
    parses, the caller must see 422 instead of {imported: 0}."""
    body = (
        "以下是导出的聊天记录\n"
        "2024-01-02 09:00:00 李四\n"
        "你好\n"
        "2024-01-02 09:01:00 王五\n"
        "在吗\n"
    )
    resp = _post(client, body, source.id)
    assert resp.status_code == 422
    assert "第一个非空行" in resp.json()["detail"]

    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        assert session.execute(select(func.count()).select_from(Event)).scalar_one() == 0


def test_blank_only_file_still_succeeds_as_noop(client, source):
    resp = _post(client, "\n\n  \n", source.id)
    assert resp.status_code == 200
    assert resp.json() == {"imported": 0, "skipped": 0}
