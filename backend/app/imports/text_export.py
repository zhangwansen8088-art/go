"""Parse exported chat text files into importable events.

Two formats are supported, matching mem-persona's corpus readers:

* WeChat export txt::

      2024-01-02 09:00:00 李四
      first line of the message
      second line of the message

  The header starts a message; every following non-header line is body text
  (multi-line messages are joined with ``\\n``).

* Generic txt::

      [2024-01-02 09:00] 李四: hello

  One message per line.

The format is decided **once per file** from the first non-blank line, the
same way mem-persona's ``looks_like_wechat`` decides. This is deliberate: a
WeChat message body may contain bracketed lines or pasted header-shaped
text, and per-line detection would tear one message into several events.
Once a file is treated as WeChat, only a WeChat header starts a new message;
every other non-blank line, bracketed included, is body. Blank lines are
dropped before a WeChat body is joined — exactly what mem-persona's WeChat
reader does, so both sides hash the same export to the same ``external_id``.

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

# Header-shaped but not the strict form. mem-persona flags the line as broken
# and skips it plus the lines that follow it until the next strict header;
# we do the same so both sides produce identical message bodies.
_WECHAT_HEADER_LOOSE = re.compile(
    r"^(\d{1,4}-\d{1,2}(?:-\d{1,2})? \d{1,2}:\d{2}(?::\d{2})?)\s+(\S.*)$"
)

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


def _make_event(happened_at: datetime, sender: str, text: str) -> ParsedEvent:
    return ParsedEvent(
        external_id=external_id_for(happened_at, sender, text),
        happened_at=happened_at,
        sender=sender,
        content=text,
    )


def _parse_wechat(lines: list[str]) -> list[ParsedEvent]:
    events: list[ParsedEvent] = []
    block_at: datetime | None = None
    block_sender: str = ""
    block_lines: list[str] = []
    broken = False  # inside a line that looked like a header but was invalid

    def flush() -> None:
        nonlocal block_at, block_sender, block_lines
        if block_at is not None:
            events.append(
                _make_event(block_at, block_sender, "\n".join(block_lines))
            )
        block_at, block_sender, block_lines = None, "", []

    for raw_line in lines:
        line = raw_line.rstrip()
        if not line.strip():
            # mem-persona drops blank lines before joining a WeChat body;
            # matching it keeps the content (and therefore the hash) identical.
            continue

        header = _WECHAT_HEADER.match(line)
        if header:
            flush()
            stamp, sender = header.groups()
            try:
                happened_at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                # A header-shaped line with an impossible timestamp: like
                # mem-persona, drop it and its follow-up lines.
                broken = True
                continue
            block_at = happened_at.replace(tzinfo=timezone.utc)
            block_sender = sender.strip()
            broken = False
            continue

        if broken:
            continue

        if _WECHAT_HEADER_LOOSE.match(line):
            # Header-shaped but malformed timestamp: mem-persona drops this
            # line and everything after it until the next strict header.
            flush()
            broken = True
            continue

        if block_at is not None:
            block_lines.append(line)

    flush()
    return events


def _parse_generic(lines: list[str]) -> list[ParsedEvent]:
    events: list[ParsedEvent] = []
    for raw_line in lines:
        line = raw_line.rstrip()
        if not line.strip():
            continue
        match = _GENERIC_LINE.match(line)
        if not match:
            continue
        stamp, sender, text = match.groups()
        try:
            happened_at = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        events.append(
            _make_event(
                happened_at.replace(tzinfo=timezone.utc), sender.strip(), text
            )
        )
    return events


def parse_text(content: str, source_id: int) -> list[ParsedEvent]:
    """Parse exported chat text into events.

    ``source_id`` is part of the interface; the id itself is not hashed
    because uniqueness is scoped in the database by
    ``UNIQUE (source_id, external_id)``.
    """
    del source_id  # uniqueness scope lives in the DB constraint

    lines = content.splitlines()
    first = next((line.rstrip() for line in lines if line.strip()), None)
    if first is None:
        return []
    if _WECHAT_HEADER.match(first):
        return _parse_wechat(lines)
    return _parse_generic(lines)
