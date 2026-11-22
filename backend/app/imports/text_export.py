"""Parse exported chat text files into importable events.

Two line formats are supported, matching mem-persona's corpus readers:

* WeChat export txt::

      2024-01-02 09:00:00 李四
      first line of the message
      second line of the message

  The header starts a message; every following non-header line is body text
  (multi-line messages are joined with ``\\n``).

* Generic txt::

      [2024-01-02 09:00] 李四: hello

  One message per line.

The two formats may be mixed in one file: a line is classified on its own,
and an open WeChat block is flushed before a generic line is read.

``external_id`` is ``sha256(f"{happened_at.isoformat()}|{sender}|{content}")[:32]``
(see the Task 2 brief). It is the sole basis for import idempotency; the
database additionally scopes uniqueness by ``(source_id, external_id)``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone

# WeChat style header: `YYYY-MM-DD HH:MM:SS nickname`, body on following lines.
_WECHAT_HEADER = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+(\S.*)$")

# Generic style line: `[YYYY-MM-DD HH:MM] nickname: body`.
_GENERIC_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\]\s*([^:]+):\s*(.*)$")


@dataclass(frozen=True)
class ParsedEvent:
    external_id: str
    happened_at: datetime
    sender: str
    content: str


def decode_text(raw: bytes) -> str:
    """Decode an exported txt file: UTF-8 (with/without BOM) or GB18030.

    WeChat exports on Windows are commonly GB18030-encoded; this mirrors the
    decoding mem-persona applies to the same kind of file.
    """
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("cannot decode file as UTF-8 or GB18030")


def external_id_for(happened_at: datetime, sender: str, content: str) -> str:
    payload = f"{happened_at.isoformat()}|{sender}|{content}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def parse_text(content: str, source_id: int) -> list[ParsedEvent]:
    """Parse exported chat text into events.

    ``source_id`` is part of the interface; the id itself is not hashed
    because uniqueness is scoped in the database by
    ``UNIQUE (source_id, external_id)``.
    """
    del source_id  # uniqueness scope lives in the DB constraint

    events: list[ParsedEvent] = []
    block_at: datetime | None = None
    block_sender: str = ""
    block_lines: list[str] = []

    def flush() -> None:
        nonlocal block_at, block_sender, block_lines
        if block_at is not None:
            text = "\n".join(block_lines)
            events.append(
                ParsedEvent(
                    external_id=external_id_for(block_at, block_sender, text),
                    happened_at=block_at,
                    sender=block_sender,
                    content=text,
                )
            )
        block_at, block_sender, block_lines = None, "", []

    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue

        generic = _GENERIC_LINE.match(line)
        if generic:
            flush()
            stamp, sender, text = generic.groups()
            happened_at = datetime.strptime(stamp, "%Y-%m-%d %H:%M").replace(
                tzinfo=timezone.utc
            )
            sender = sender.strip()
            events.append(
                ParsedEvent(
                    external_id=external_id_for(happened_at, sender, text),
                    happened_at=happened_at,
                    sender=sender,
                    content=text,
                )
            )
            continue

        header = _WECHAT_HEADER.match(line)
        if header:
            flush()
            stamp, sender = header.groups()
            block_at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc
            )
            block_sender = sender.strip()
            continue

        if block_at is not None:
            block_lines.append(line)

    flush()
    return events
