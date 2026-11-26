"""One Telegram line when an address is clearly being probed.

The login throttle already refuses a client after ``MAX_FAILURES`` inside the
window. Refusing is not the same as telling anyone: without this, a spray runs
quietly until someone happens to open the login history.

When it fires matters. It must fire on the transition — the attempt that pushes
a client from "too many failures to ignore" to "blocked" — and not once per
refused request, or one attacker turns the operator's phone into a pager.

Silence on a normal typo: five failures inside fifteen minutes is the line the
throttle itself draws, so this reuses it rather than inventing a second number.
"""

import uuid
from datetime import datetime, timezone

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture(autouse=True)
def _clean_limits():
    """The throttle's counters live in process memory and survive a test."""
    from app import login_limits

    login_limits.reset()
    yield
    login_limits.reset()


def _settings(monkeypatch, chat: str | None = "999"):
    from app.config import settings

    monkeypatch.setattr(settings, "notify_chat_id", chat, raising=False)
    monkeypatch.setattr(settings, "notify_enabled", True, raising=False)
    return settings


def _captured(monkeypatch) -> list[str]:
    from app.gateways import telegram

    sent: list[str] = []
    monkeypatch.setattr(telegram, "send_text", lambda chat_id, text: sent.append(text))
    return sent


def _fail(client_ip: str, times: int) -> None:
    from app import login_limits

    for _ in range(times):
        login_limits.record_failure(client_ip)


def test_a_normal_typo_does_not_notify(monkeypatch):
    from app import login_alert

    _settings(monkeypatch)
    sent = _captured(monkeypatch)

    login_alert.check("203.0.113.5")

    assert sent == []


def test_the_blocking_threshold_notifies_once(monkeypatch):
    from app import login_limits, login_alert

    _settings(monkeypatch)
    sent = _captured(monkeypatch)
    ip = "203.0.113.6"

    _fail(ip, login_limits.MAX_FAILURES)
    login_alert.check(ip)

    assert len(sent) == 1
    assert ip in sent[0]
    assert str(login_limits.MAX_FAILURES) in sent[0]


def test_another_request_after_the_alert_stays_quiet(monkeypatch):
    """One attacker must not turn the operator's phone into a pager."""
    from app import login_limits, login_alert

    _settings(monkeypatch)
    sent = _captured(monkeypatch)
    ip = "203.0.113.7"

    _fail(ip, login_limits.MAX_FAILURES)
    for _ in range(5):
        login_alert.check(ip)

    assert len(sent) == 1


def test_a_different_address_alerts_on_its_own(monkeypatch):
    from app import login_limits, login_alert

    _settings(monkeypatch)
    sent = _captured(monkeypatch)

    _fail("203.0.113.8", login_limits.MAX_FAILURES)
    login_alert.check("203.0.113.8")
    _fail("203.0.113.9", login_limits.MAX_FAILURES)
    login_alert.check("203.0.113.9")

    assert len(sent) == 2
    assert "203.0.113.8" in sent[0]
    assert "203.0.113.9" in sent[1]


def test_no_chat_configured_means_no_message_and_no_crash(monkeypatch):
    from app import login_limits, login_alert

    _settings(monkeypatch, chat=None)
    sent = _captured(monkeypatch)

    _fail("203.0.113.10", login_limits.MAX_FAILURES)
    login_alert.check("203.0.113.10")

    assert sent == []


def test_a_failing_telegram_does_not_raise(monkeypatch):
    """An alert that cannot be sent must not make the login path fail."""
    from app import login_limits, login_alert
    from app.gateways import telegram

    _settings(monkeypatch)
    monkeypatch.setattr(
        telegram, "send_text", lambda chat_id, text: (_ for _ in ()).throw(RuntimeError("down"))
    )

    _fail("203.0.113.11", login_limits.MAX_FAILURES)
    login_alert.check("203.0.113.11")  # must not raise


def test_a_successful_login_rearms_the_alert(monkeypatch):
    """After the client is cleared, a fresh burst must alert again."""
    from app import login_limits, login_alert

    _settings(monkeypatch)
    sent = _captured(monkeypatch)
    ip = "203.0.113.12"

    _fail(ip, login_limits.MAX_FAILURES)
    login_alert.check(ip)
    login_limits.clear(ip)
    login_alert.forget(ip)
    _fail(ip, login_limits.MAX_FAILURES)
    login_alert.check(ip)

    assert len(sent) == 2

def test_the_login_endpoint_raises_the_alert_on_the_blocking_attempt(monkeypatch):
    """End to end: the real endpoint, not just the helper."""
    from fastapi.testclient import TestClient

    from app import auth as _auth
    from app.main import create_app

    _settings(monkeypatch)
    sent = _captured(monkeypatch)
    monkeypatch.setattr(_auth, "is_configured", lambda: True)

    ip = "203.0.113.20"
    with TestClient(create_app()) as client:
        for _ in range(5):
            client.post(
                "/api/auth/login",
                json={"email": "nobody@example.com", "password": "x"},
                headers={"x-real-ip": ip},
            )

    assert len(sent) == 1
    assert ip in sent[0]
