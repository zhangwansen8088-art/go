"""The tidy notification: one line, best effort, never a reason to fail.

The proposals are the product; the Telegram line is a courtesy. A gateway
outage must therefore leave the task successful — an operator who sees no
message can still find the candidates in the review list.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"notify-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def test_a_failed_notification_does_not_fail_the_task(monkeypatch):
    from app.config import settings
    from app.super_agent.workflows import daily_tidy

    monkeypatch.setattr(settings, "digest_chat_id", "123", raising=False)
    monkeypatch.setattr(settings, "digest_user_id", None, raising=False)

    from app.gateways import telegram

    def boom(chat_id, text):
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(telegram, "send_text", boom)

    # Must not raise: the proposals were already stored.
    daily_tidy._notify(_user(), "2026-11-26", candidates=3, conflicts=1)


def test_nothing_to_report_means_no_message(monkeypatch):
    from app.config import settings
    from app.super_agent.workflows import daily_tidy
    from app.gateways import telegram

    monkeypatch.setattr(settings, "digest_chat_id", "123", raising=False)
    sent = []
    monkeypatch.setattr(
        telegram, "send_text", lambda chat_id, text: sent.append(text)
    )

    daily_tidy._notify(_user(), "2026-11-26", candidates=0, conflicts=0)
    assert sent == []


def test_the_line_names_the_conflict_count(monkeypatch):
    from app.config import settings
    from app.super_agent.workflows import daily_tidy
    from app.gateways import telegram

    monkeypatch.setattr(settings, "digest_chat_id", "123", raising=False)
    monkeypatch.setattr(settings, "digest_user_id", None, raising=False)
    sent = []
    monkeypatch.setattr(
        telegram, "send_text", lambda chat_id, text: sent.append(text)
    )

    daily_tidy._notify(_user(), "2026-11-26", candidates=2, conflicts=1)
    assert len(sent) == 1
    assert "2 条候选" in sent[0]
    assert "冲突" in sent[0]
