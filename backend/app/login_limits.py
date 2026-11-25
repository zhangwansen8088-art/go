"""Login failure throttling, in process.

One API container serves this deployment, so a dict is enough; a restart
forgets the counters, which is an acceptable trade for zero dependencies and
zero Redis round trips on the login path.

The key is the client address as nginx reports it (``X-Real-IP``, set from
``$remote_addr``). ``X-Forwarded-For`` is *not* used: nginx appends to it, so
its first entry is whatever the client claimed.
"""

from __future__ import annotations

import threading
import time

from fastapi import Request

#: Failures allowed inside one window before the client is refused outright.
MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60
#: Hard cap on tracked clients. An attacker rotating addresses must not turn
#: this dict into a slow memory leak; least-recently-active keys are dropped.
MAX_KEYS = 5000

_lock = threading.Lock()
_failures: dict[str, list[float]] = {}


def _prune(now: float) -> None:
    """Drop keys whose entries have all left the window, then trim to cap.

    Called with ``_lock`` held from every public entry point; the table is
    small in normal operation and a full scan is cheap.
    """
    stale = [key for key in _failures if not _recent(key, now)]
    for key in stale:
        _failures.pop(key, None)


def _evict_one_if_full(key: str) -> None:
    """Make room for a brand-new key by dropping the least recently active.

    O(n) per new key only while full; the sort-the-whole-table alternative
    would cost more than the sweep it saves.
    """
    if key in _failures or len(_failures) < MAX_KEYS:
        return
    oldest = min(_failures, key=lambda k: max(_failures[k]))
    _failures.pop(oldest, None)


def client_key(request: Request) -> str:
    real = (request.headers.get("x-real-ip") or "").strip()
    if real:
        return real
    return request.client.host if request.client else "unknown"


def _recent(key: str, now: float) -> list[float]:
    return [t for t in _failures.get(key, []) if now - t < WINDOW_SECONDS]


def is_blocked(key: str, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _lock:
        _prune(now)
        recent = _recent(key, now)
        if recent:
            _failures[key] = recent
        else:
            _failures.pop(key, None)
        return len(recent) >= MAX_FAILURES


def retry_after(key: str, now: float | None = None) -> int:
    """Seconds until the oldest counted failure leaves the window."""
    now = time.monotonic() if now is None else now
    with _lock:
        _prune(now)
        recent = _recent(key, now)
    if not recent:
        return 0
    return max(1, int(WINDOW_SECONDS - (now - min(recent))))


def record_failure(key: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    with _lock:
        _prune(now)
        _evict_one_if_full(key)
        recent = _recent(key, now)
        recent.append(now)
        _failures[key] = recent


def clear(key: str) -> None:
    with _lock:
        _failures.pop(key, None)


def reset() -> None:
    """Drop every counter — for tests and manual unblocking."""
    with _lock:
        _failures.clear()
