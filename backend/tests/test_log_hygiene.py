"""Business logs must not carry message text, prompts or provider payloads.

The instant-notice work already showed that a request URL can smuggle a
secret into the log; this pins the other half — the app's own log lines.
"""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"

#: Fields whose value is user content or a credential.
BANNED_ARGS = (
    "content",
    "event.content",
    "prompt",
    "payload",
    "response.text",
    "response.content",
    "api_key",
    "password",
    "token",
)


def _log_calls() -> list[tuple[Path, int, str]]:
    calls = []
    for path in APP.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if re.search(r"logger\.(info|warning|error|exception|debug)\(", line):
                calls.append((path, number, line))
    return calls


def test_log_calls_do_not_interpolate_user_content_or_secrets():
    offenders = []
    for path, number, line in _log_calls():
        for banned in BANNED_ARGS:
            if banned in line:
                offenders.append(
                    f"{path.relative_to(APP.parent)}:{number}: {line.strip()[:80]}"
                )
    assert offenders == [], "\n".join(offenders)


def test_the_scan_sees_the_real_log_statements():
    # A scan that finds nothing is usually a broken scan.
    assert len(_log_calls()) >= 30
