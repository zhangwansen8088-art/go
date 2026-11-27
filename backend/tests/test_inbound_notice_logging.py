"""A notice that claims to have gone out must have gone out.

The inbound-notice task records ``sent=True`` as soon as ``_send`` returns, and
``_send`` was a bare call: a Telegram outage produced a "succeeded" task, no
message, and no line anywhere saying why. The same class of gap the digest had,
found by asking the same question of every outbound path rather than only the
one that happened to break.

What the logs now carry: the recipient on the way out, and the reason on the way
back if it failed. Together they answer "did that 3am message reach me?" without
opening Telegram.
"""

import pytest


@pytest.fixture(autouse=True)
def _database(database_url):
    yield


@pytest.fixture(autouse=True)
def _logger_enabled():
    """Alembic's env.py runs fileConfig(disable_existing_loggers=True), which
    switches off loggers created before it. Other tests trigger that."""
    import logging

    from app.super_agent.workflows import inbound_notice as mod

    mod.logger.disabled = False
    mod.logger.setLevel(logging.DEBUG)
    yield
    mod.logger.disabled = False


def _stub(monkeypatch, *, raises: Exception | None = None):
    from app.super_agent.workflows import inbound_notice as mod

    calls = []

    def fake(chat, text):
        calls.append((chat, text))
        if raises is not None:
            raise raises
        return {"ok": True}

    monkeypatch.setattr(mod.telegram, "send_text", fake)
    return calls


def test_a_sent_notice_logs_the_recipient(monkeypatch, caplog):
    from app.super_agent.workflows import inbound_notice as mod

    calls = _stub(monkeypatch)

    with caplog.at_level("INFO", logger=mod.logger.name):
        mod._send("999", "新消息")

    assert calls == [("999", "新消息")]
    assert any("999" in rec.message for rec in caplog.records)


def test_a_failed_notice_is_logged_and_still_raises(monkeypatch, caplog):
    """The worker must see the failure — a swallowed error would leave the task
    looking successful with nothing delivered."""
    from app.super_agent.workflows import inbound_notice as mod

    _stub(monkeypatch, raises=RuntimeError("telegram sendMessage returned 401"))

    with caplog.at_level("WARNING", logger=mod.logger.name):
        with pytest.raises(RuntimeError):
            mod._send("999", "新消息")

    assert any(
        "999" in rec.message and "failed" in rec.message.lower()
        for rec in caplog.records
    )


def test_the_notice_text_is_not_echoed_into_the_log(monkeypatch, caplog):
    """The log says where a message went, not what it said: message content is
    the user's, and log files get copied around."""
    from app.super_agent.workflows import inbound_notice as mod

    _stub(monkeypatch)
    secret = "这是私密内容不要进日志"

    with caplog.at_level("INFO", logger=mod.logger.name):
        mod._send("999", secret)

    for record in caplog.records:
        assert secret not in record.getMessage()
