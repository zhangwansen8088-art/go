"""回填脚本：把历史私聊事件归属到联系人。

覆盖 docs/plans/2026-11-28-contact-backfill.md 里承诺的边界：只私聊、只已知平台、
跳过软删除、可重复执行、dry-run 不写库、名字规则和运行时一致。
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"backfill-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _source(user_id: int, kind: str) -> int:
    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind=kind, label=f"{kind}-源")
        session.add(source)
        session.commit()
        return source.id


def _event(
    user_id: int,
    source_id: int,
    sender: str,
    *,
    sender_name: str | None = None,
    chat_id: str | None = None,
    deleted: bool = False,
    minutes_ago: int = 0,
) -> int:
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        event = Event(
            user_id=user_id,
            source_id=source_id,
            sender=sender,
            sender_name=sender_name,
            chat_id=chat_id,
            content="历史消息",
            external_id=f"ext-{uuid.uuid4().hex}",
            happened_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
            deleted_at=datetime.now(timezone.utc) if deleted else None,
        )
        session.add(event)
        session.commit()
        return event.id


def _run(apply: bool):
    from app.db import SessionLocal
    from tools.backfill_contacts import backfill

    with SessionLocal() as session:
        report = backfill(session, apply=apply)
        if apply:
            session.commit()
        return report


def _contacts(user_id: int) -> list:
    from app.db import SessionLocal
    from app.models.contact import Contact

    with SessionLocal() as session:
        return list(
            session.execute(
                select(Contact).where(Contact.user_id == user_id).order_by(Contact.id)
            ).scalars()
        )


def _event_contact(event_id: int) -> int | None:
    from app.db import SessionLocal
    from app.models.event import Event

    with SessionLocal() as session:
        return session.get(Event, event_id).contact_id


def test_dry_run_writes_nothing_but_reports_what_it_would_do():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    first = _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=30)
    second = _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=10)

    report = _run(apply=False)

    assert report.as_dict()["identities"] == 1
    assert report.as_dict()["events_linked"] == 2
    assert _contacts(user_id) == []
    assert _event_contact(first) is None and _event_contact(second) is None


def test_apply_creates_one_contact_and_links_every_private_event():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    first = _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=30)
    second = _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=10)

    report = _run(apply=True)

    contacts = _contacts(user_id)
    assert len(contacts) == 1
    assert contacts[0].display_name == "阿明"
    assert contacts[0].auto_reply_level == 0
    assert contacts[0].id == report.created_contact_ids[0]
    assert report.reused_contacts == 0
    assert _event_contact(first) == contacts[0].id
    assert _event_contact(second) == contacts[0].id


def test_running_again_changes_nothing():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    _event(user_id, source_id, "8521", sender_name="阿明")

    _run(apply=True)
    second = _run(apply=True)

    assert second.as_dict()["identities"] == 0
    assert second.as_dict()["events_linked"] == 0
    assert second.created_contact_ids == []
    assert len(_contacts(user_id)) == 1


def test_two_people_sharing_a_name_get_two_contacts():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    first = _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=20)
    second = _event(user_id, source_id, "9999", sender_name="阿明", minutes_ago=10)

    _run(apply=True)

    contacts = _contacts(user_id)
    assert len(contacts) == 2
    names = sorted(c.display_name for c in contacts)
    assert names[0] == "阿明"
    # 撞名时用 handle 区分，与 app.contacts._name_for 一致。
    assert names[1] == "阿明（9999）"
    assert _event_contact(first) != _event_contact(second)


def test_group_messages_get_no_contact():
    user_id = _user()
    source_id = _source(user_id, "telegram")
    group = _event(user_id, source_id, "42", chat_id="-1001234")
    private = _event(user_id, source_id, "42", sender_name="小明", minutes_ago=5)

    _run(apply=True)

    assert _event_contact(group) is None
    contacts = _contacts(user_id)
    assert len(contacts) == 1
    assert _event_contact(private) == contacts[0].id


def test_soft_deleted_and_import_sources_are_ignored():
    user_id = _user()
    whatsapp = _source(user_id, "whatsapp")
    imported = _source(user_id, "import")
    deleted = _event(user_id, whatsapp, "8521", sender_name="阿明", deleted=True)
    from_import = _event(user_id, imported, "张三", sender_name="张三")

    report = _run(apply=True)

    assert report.as_dict()["identities"] == 0
    assert _contacts(user_id) == []
    assert _event_contact(deleted) is None
    assert _event_contact(from_import) is None


def test_an_existing_contact_is_reused_not_duplicated():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    contact_id = _run_with_existing_contact(user_id, source_id)
    event_id = _event(user_id, source_id, "8521", sender_name="阿明")

    report = _run(apply=True)

    contacts = _contacts(user_id)
    assert len(contacts) == 1
    assert contacts[0].id == contact_id
    assert report.reused_contacts == 1
    assert report.created_contact_ids == []
    assert _event_contact(event_id) == contact_id


def _run_with_existing_contact(user_id: int, source_id: int) -> int:
    """模拟"联系人已由控制台手工建好，历史事件还没挂"。"""
    del source_id
    from app.contacts import ensure_contact
    from app.db import SessionLocal

    with SessionLocal() as session:
        contact_id = ensure_contact(session, user_id, "whatsapp", "8521", "阿明")
        session.commit()
        return contact_id


def test_the_name_comes_from_the_newest_non_empty_sender_name():
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    _event(user_id, source_id, "8521", sender_name=None, minutes_ago=30)
    _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=20)
    _event(user_id, source_id, "8521", sender_name=None, minutes_ago=10)

    _run(apply=True)

    assert _contacts(user_id)[0].display_name == "阿明"


def test_a_sender_with_no_name_falls_back_to_the_handle():
    user_id = _user()
    source_id = _source(user_id, "telegram")
    _event(user_id, source_id, "42")

    _run(apply=True)

    assert _contacts(user_id)[0].display_name == "42"


def test_ids_out_file_lists_created_contacts(tmp_path):
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    _event(user_id, source_id, "8521", sender_name="阿明")
    out = tmp_path / "ids.json"

    from tools.backfill_contacts import main

    assert main(["--apply", "--ids-out", str(out)]) == 0

    import json

    ids = json.loads(out.read_text(encoding="utf-8"))
    assert ids == [c.id for c in _contacts(user_id)]


def test_total_contact_count_is_what_the_report_says():
    """报告里的 created_contacts 必须等于库里真实新增的行数。"""
    user_id = _user()
    source_id = _source(user_id, "whatsapp")
    _event(user_id, source_id, "8521", sender_name="阿明", minutes_ago=20)
    _event(user_id, source_id, "9999", sender_name="小红", minutes_ago=10)

    report = _run(apply=True)

    from app.db import SessionLocal
    from app.models.contact import Contact

    with SessionLocal() as session:
        total = session.execute(
            select(func.count()).select_from(Contact).where(Contact.user_id == user_id)
        ).scalar_one()
    assert total == len(report.created_contact_ids) == 2
