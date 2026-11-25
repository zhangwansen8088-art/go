"""Clip one message before it becomes part of a model prompt.

A single imported line can be megabytes long (a forwarded log, a pasted
document). Sending it whole is expensive and can exceed the provider's context
window; the stored event keeps the original, only the prompt is clipped.
"""

from __future__ import annotations

MAX_MESSAGE_CHARS = 4000


def clip_message(content: str) -> str:
    if len(content) <= MAX_MESSAGE_CHARS:
        return content
    return content[:MAX_MESSAGE_CHARS] + f"…（消息过长，已在第 {MAX_MESSAGE_CHARS} 字处截断）"
