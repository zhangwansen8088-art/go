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

_lock = threading.Lock()
_failures: dict[str, list[float]] = {}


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
        recent = _recent(key, now)
    if not recent:
        return 0
    return max(1, int(WINDOW_SECONDS - (now - min(recent))))


def record_failure(key: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    with _lock:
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
