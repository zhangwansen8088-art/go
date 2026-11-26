"""A digest that claims success must have said something.

The task row records ``succeeded`` whenever the workflow returned — including
when the Telegram call silently did nothing. The operator's only way to answer
"did my summary go out?" was to check Telegram by hand, and an outage looked
exactly like a quiet day.

Two log lines close that: one when the message is handed to the gateway, one
when it comes back. A digest with no matching pair is a failure the logs can
show.
"""

import pytest


@pytest.fixture(autouse=True)
def _database(database_url):
    """app.config builds settings at import; the URL must exist first."""
    yield


@pytest.fixture(autouse=True)
def _logger_enabled(database_url):
    """Alembic's env.py calls fileConfig(disable_existing_loggers=True), which
    switches off any logger created before it ran. Other tests in the suite
    trigger that, so the module logger has to be switched back on here."""
    import logging

    from app.super_agent.workflows import daily_digest as mod

    mod.logger.disabled = False
    mod.logger.setLevel(logging.DEBUG)
    yield
    mod.logger.disabled = False


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "digest_chat_id", "999", raising=False)
    monkeypatch.setattr(settings, "digest_enabled", True, raising=False)
    monkeypatch.setattr(settings, "digest_timezone", "Asia/Shanghai", raising=False)
    return settings


def _stub(monkeypatch, *, raises: Exception | None = None):
    from app.super_agent.workflows import daily_digest as mod

    calls = []

    def fake(chat, text):
        calls.append((chat, text))
        if raises is not None:
            raise raises
        return {"ok": True}

    monkeypatch.setattr(mod.telegram, "send_text", fake)
    return calls


def test_a_sent_digest_logs_where_it_went(monkeypatch, caplog):
    from app.super_agent.workflows import daily_digest as mod

    calls = _stub(monkeypatch)

    # Capture on the module's own logger: other tests in the suite adjust the
    # root logger's level, so a root-level capture misses these lines.
    with caplog.at_level("INFO", logger=mod.logger.name):
        mod._send("999", "hello")

    assert calls == [("999", "hello")]
    assert any("999" in rec.message for rec in caplog.records)


def test_a_failed_send_is_logged_as_a_failure(monkeypatch, caplog):
    from app.super_agent.workflows import daily_digest as mod

    _stub(monkeypatch, raises=RuntimeError("telegram sendMessage returned 401"))

    with caplog.at_level("WARNING", logger=mod.logger.name):
        with pytest.raises(RuntimeError):
            mod._send("999", "hello")

    assert any(
        "999" in rec.message and "failed" in rec.message.lower()
        for rec in caplog.records
    )
