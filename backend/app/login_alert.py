"""One Telegram line when an address is clearly being probed.

Refusing a client and telling anyone about it are two different jobs. The login
throttle already refuses; this is the telling. Without it a spray runs quietly
until somebody happens to open the sign-in history.

When it fires matters. It fires on the **transition** — the attempt that pushes
a client from "a few failures" to "blocked at the throttle's own threshold" —
and not once per refused request, or one attacker turns the operator's phone
into a pager.

The threshold is the throttle's, not a second invented number: five failures in
fifteen minutes already means "this is not a typo" to the rest of the system.

State is in process memory, like the counters it watches. A restart forgets
which addresses have already been reported, so at worst one extra message goes
out after a restart.
"""

from __future__ import annotations

import logging
import threading

from app import login_limits

logger = logging.getLogger(__name__)

#: Addresses already reported. Small and pruned lazily: one entry per client
#: currently at or past the threshold in the throttle's window.
_reported: set[str] = set()
_lock = threading.Lock()


def _settings():
    from app.config import settings

    return settings


def _message(ip: str) -> str:
    return (
        f"⚠️ 登录失败告警：{ip} 在 "
        f"{login_limits.WINDOW_SECONDS // 60} 分钟内失败 "
        f"{login_limits.MAX_FAILURES} 次，已被限流拒绝。\n"
        "如果不是你自己在试密码，建议改密码并「登出其他设备」，"
        "然后在控制台「登录记录」里核对来源。"
    )


def check(ip: str) -> None:
    """Report ``ip`` once if it has reached the throttle's threshold.

    Called after a failed login, before the 429 is returned. Never raises: an
    alert that cannot be delivered must not break the login path, which is
    already refusing the request for its own reasons.
    """
    if not ip:
        return
    if not login_limits.is_blocked(ip):
        return

    with _lock:
        if ip in _reported:
            return
        _reported.add(ip)

    settings = _settings()
    if not (settings.notify_enabled and settings.notify_chat_id):
        # Marked as reported above on purpose: once notifications are switched
        # on, an old, already-handled address should not produce a backlog.
        return

    try:
        from app.gateways import telegram

        telegram.send_text(settings.notify_chat_id, _message(ip))
    except Exception:
        logger.exception("login alert for %s could not be sent", ip)
    else:
        logger.info(
            "login alert: sent to chat %s for %s", settings.notify_chat_id, ip
        )


def forget(ip: str) -> None:
    """Allow ``ip`` to alert again — called when its failures are cleared.

    A successful sign-in clears the throttle's counter; the next burst from that
    address is a new event and deserves its own message.
    """
    with _lock:
        _reported.discard(ip)