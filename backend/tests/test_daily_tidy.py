"""Daily memory tidy-up: yesterday's conversations become reviewed candidates.

Three properties matter here, and each has a test below:

* a candidate remembers **whose** fact it is (a contact), so approval files it
  under that person instead of into the account-wide pile;
* a fact that **contradicts** an approved memory is surfaced for a decision,
  never written over the old one;
* the same fact said twice on one day yields **one** candidate.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

TZ = timezone(timedelta(hours=8))


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def settings_on(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "notify_enabled", False, raising=False)
    # No chat configured: these tests are about the candidates, and the
    # courtesy line has its own test file (test_daily_tidy_notify.py).
    monkeypatch.setattr(settings, "digest_chat_id", None, raising=False)
    return settings


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"tidy-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _contact(user_id: int, name: str) -> int:
    from app.db import SessionLocal
    from app.models.contact import Contact

    with SessionLocal() as session:
        contact = Contact(user_id=user_id, display_name=name, relation="friend")
        session.add(contact)
        session.commit()
        return contact.id


def _events(user_id: int, contact_id: int | None, contents: list[str]) -> None:
    from app.db import SessionLocal
    from app.models.event import Event
    from app.models.source import DataSource

    with SessionLocal() as session:
        source = DataSource(user_id=user_id, kind="whatsapp", label="整理测试")
        session.add(source)
        session.flush()
        now = datetime.now(timezone.utc)
        for text in contents:
            session.add(
                Event(
                    user_id=user_id,
                    source_id=source.id,
                    sender="15551234567",
                    content=text,
                    external_id=f"e-{uuid.uuid4().hex}",
                    happened_at=now,
                    contact_id=contact_id,
                    status="ready",
                )
            )
        session.commit()


def _memory(user_id: int, contact_id: int | None, content: str) -> int:
    from app.db import SessionLocal
    from app.models.memory import Memory

    with SessionLocal() as session:
        memory = Memory(
            user_id=user_id,
            contact_id=contact_id,
            content=content,
            source_event_ids=[],
            approved_at=datetime.now(timezone.utc),
        )
        session.add(memory)
        session.commit()
        return memory.id


def _stub_model(monkeypatch, replies: list[str]):
    from app.super_agent.workflows import daily_tidy

    queue = list(replies)

    class _Result:
        def __init__(self, content: str) -> None:
            self.content = content
            self.provider = "test"
            self.model = "test"
            self.input_tokens = 0
            self.output_tokens = 0

    def fake(system, user, **kwargs):
        return _Result(queue.pop(0) if queue else '{"candidates": []}')

    monkeypatch.setattr(daily_tidy.model_gateway, "generate", fake)


def _task(user_id: int):
    from app.db import SessionLocal
    from app.models.task import Task

    with SessionLocal() as session:
        task = Task(
            task_type="daily_tidy",
            idempotency_key=f"tidy-{uuid.uuid4().hex}",
            payload={"user_id": user_id},
        )
        session.add(task)
        session.commit()
        return task.id


def test_a_candidate_remembers_whose_fact_it_is(settings_on, monkeypatch):
    from app.db import SessionLocal
    from app.models.memory_proposal import MemoryProposal
    from app.models.task import Task
    from app.super_agent.workflows import daily_tidy

    user_id = _user()
    wang = _contact(user_id, "客户王")
    _events(user_id, wang, ["我们公司下个月搬到滨江"])

    _stub_model(
        monkeypatch,
        ['{"candidates": [{"memory": "客户王的公司下个月搬到滨江", "contact": "客户王"}]}'],
    )

    with SessionLocal() as session:
        daily_tidy.run(session, session.get(Task, _task(user_id)))
        session.commit()
        proposals = session.query(MemoryProposal).all()

    assert len(proposals) == 1
    assert proposals[0].content == "客户王的公司下个月搬到滨江"
    assert proposals[0].contact_id == wang


def test_a_contradiction_is_flagged_instead_of_overwriting(settings_on, monkeypatch):
    from app.db import SessionLocal
    from app.models.memory import Memory
    from app.models.task import Task
    from app.super_agent.workflows import daily_tidy

    user_id = _user()
    mom = _contact(user_id, "妈妈")
    old_id = _memory(user_id, mom, "妈妈住在城东")
    _events(user_id, mom, ["我搬到城西了"])

    _stub_model(
        monkeypatch,
        ['{"candidates": [{"memory": "妈妈住在城西", "contact": "妈妈"}]}'],
    )

    with SessionLocal() as session:
        result = daily_tidy.run(session, session.get(Task, _task(user_id)))
        session.commit()

    # The old memory is untouched; the new one waits for a human decision and
    # says which memory it conflicts with.
    with SessionLocal() as session:
        old = session.get(Memory, old_id)
        assert old.content == "妈妈住在城东"
    assert result.conflicts_flagged >= 1


def test_the_same_fact_twice_makes_one_candidate(settings_on, monkeypatch):
    from app.db import SessionLocal
    from app.models.memory_proposal import MemoryProposal
    from app.models.task import Task
    from app.super_agent.workflows import daily_tidy

    user_id = _user()
    friend = _contact(user_id, "小王")
    _events(user_id, friend, ["周末去爬山", "周末又去爬山了"])

    _stub_model(
        monkeypatch,
        [
            '{"candidates": ['
            '{"memory": "小王喜欢爬山", "contact": "小王"},'
            '{"memory": "小王喜欢爬山", "contact": "小王"}]}'
        ],
    )

    with SessionLocal() as session:
        daily_tidy.run(session, session.get(Task, _task(user_id)))
        session.commit()
        proposals = session.query(MemoryProposal).all()

    assert len(proposals) == 1


def test_a_quiet_day_creates_nothing_and_does_not_call_the_model(settings_on, monkeypatch):
    from app.db import SessionLocal
    from app.models.memory_proposal import MemoryProposal
    from app.models.task import Task
    from app.super_agent.workflows import daily_tidy

    user_id = _user()
    called = []
    monkeypatch.setattr(
        daily_tidy.model_gateway, "generate", lambda s, u, **kw: called.append(1)
    )

    with SessionLocal() as session:
        result = daily_tidy.run(session, session.get(Task, _task(user_id)))
        session.commit()
        proposals = session.query(MemoryProposal).all()

    assert proposals == []
    assert called == []
    assert result.candidates == 0


def test_an_unknown_contact_name_is_not_guessed(settings_on, monkeypatch):
    """A name the model invents must not attach the fact to a stranger."""
    from app.db import SessionLocal
    from app.models.memory_proposal import MemoryProposal
    from app.models.task import Task
    from app.super_agent.workflows import daily_tidy

    user_id = _user()
    wang = _contact(user_id, "客户王")
    _events(user_id, wang, ["下个月搬办公室"])
    _stub_model(
        monkeypatch,
        ['{"candidates": [{"memory": "下个月搬办公室", "contact": "不存在的人"}]}'],
    )

    with SessionLocal() as session:
        daily_tidy.run(session, session.get(Task, _task(user_id)))
        session.commit()
        proposals = session.query(MemoryProposal).all()

    assert len(proposals) == 1
    # Falls back to the contact the conversation actually belongs to.
    assert proposals[0].contact_id == wang
