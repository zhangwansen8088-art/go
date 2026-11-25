"""The failure counter must not grow without bound."""

from app import login_limits


def setup_function():
    login_limits.reset()


def test_stale_entries_are_pruned(monkeypatch):
    login_limits.record_failure("old-ip", now=0.0)
    assert "old-ip" in login_limits._failures

    # Inside the window it is still tracked …
    assert login_limits.is_blocked("old-ip", now=10.0) is False
    assert "old-ip" in login_limits._failures

    # … past it, the next call sweeps it away.
    login_limits.record_failure("fresh-ip", now=login_limits.WINDOW_SECONDS + 5)
    assert "old-ip" not in login_limits._failures
    assert "fresh-ip" in login_limits._failures


def test_the_table_is_capped(monkeypatch):
    now = 100.0
    for index in range(login_limits.MAX_KEYS + 1000):
        login_limits.record_failure(f"ip-{index}", now=now)

    assert len(login_limits._failures) <= login_limits.MAX_KEYS
    # The most recent keys survive the trimming.
    assert f"ip-{login_limits.MAX_KEYS + 999}" in login_limits._failures
