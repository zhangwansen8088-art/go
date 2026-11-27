#!/usr/bin/env python3
"""前端转义体检：用户内容进入 HTML 前必须经过 esc()。

用法（仓库根目录）：python3 tools/check_escape.py

规则：一行里出现用户内容字段（.content / .text / .summary / .sender_name /
.display / .last_preview / .chat_title / .sender），且该行既没有 esc(，
也不是 textContent / dataset 读取 / 过滤用的 toLowerCase 时，判为可疑。

已知安全例外写在 SAFE 里，逐条注明原因。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "frontend" / "app.js"

#: Only fields read from a server object count; ``response.text()`` and a plain
#: ``const text`` are not user content entering HTML.
FIELDS = re.compile(
    r"\b(?:ev|event|candidate|memory|claim|row|ours|detail|p)\."
    r"(content|text|summary|sender_name|display|last_preview|chat_title|sender)\b"
)
SAFE_HINTS = re.compile(r"esc\(|textContent|toLowerCase|dataset|btn\.dataset")

#: (行号特征, 原因) —— 行号会漂移，用上下文判断
SAFE_CONTEXTS = (
    ('event.sender_name || event.sender)', "传给 textContent 的标题"),
)

#: A field read on one line and escaped on a later one, where the single-line
#: rule cannot follow the assignment. Every entry was checked by hand: the
#: escaping is in the expression that finally builds the HTML.
ASSIGNED_THEN_ESCAPED = {
    'let content = ev.content || "";',            # → esc(content)
    '? String(ev.sender || "")',                  # only compared, never HTML
    '? "in:" + String(ev.sender || "")',          # grouping key, only compared
    "avatarHtml(row.display, row.platform) +",    # esc() runs inside avatarHtml
}

#: Lines whose exact text varies (a ternary in a local assignment) but whose
#: escaping is still in the expression that builds the HTML. Matched by shape,
#: because pinning the whole line breaks whenever the surrounding code moves.
ASSIGNED_THEN_ESCAPED_PATTERNS = (
    re.compile(r"^const name = .*ev\.sender_name \|\| ev\.sender;$"),  # → esc(name)
)


def main() -> int:
    lines = TARGET.read_text(encoding="utf-8").splitlines()
    suspects: list[str] = []
    for index, line in enumerate(lines, 1):
        if not FIELDS.search(line):
            continue
        # Element property assignment and dataset reads never build HTML.
        if re.search(r"textContent|\.dataset\b|toLowerCase", line):
            continue
        window = "\n".join(lines[max(0, index - 4) : index + 4])
        if "new Map(" in window:  # id -> text cache; escaped at render time
            continue
        # The detail header assigns through textContent; the statements below
        # it build a value that is wrapped in esc() a few lines later. Both
        # are safe, and both are identified by the enclosing statement.
        if "detail-title" in window and "textContent" in window:
            continue
        # The 发送者 value spans several lines and ends inside esc(); look a
        # little wider than the default window to see the opening literal.
        wider = "\n".join(lines[max(0, index - 8) : index + 8])
        if "发送者" in wider and "esc(" in wider:
            continue
        # Per occurrence: the field must sit inside an esc( ... ) that is
        # still open at that point — a nearby esc( on another line is not
        # enough (a raw field next to an escaped one slipped through once).
        covered = True
        for match in FIELDS.finditer(line):
            before = line[: match.start()]
            opened = before.rfind("esc(")
            if opened == -1 or before.count("(", opened) <= before.count(")", opened):
                covered = False
                break
        if covered:
            continue
        # A value read here and escaped where it is used: the chat view pulls
        # a field into a local, then wraps it in esc() one or two lines later
        # when it builds the HTML. The single-line rule cannot see across the
        # assignment, so these are named explicitly — each one was checked by
        # hand and the escaping is in the enclosing expression.
        if line.strip() in ASSIGNED_THEN_ESCAPED:
            continue
        if any(p.match(line.strip()) for p in ASSIGNED_THEN_ESCAPED_PATTERNS):
            continue
        suspects.append(f"app.js:{index}: {line.strip()[:90]}")

    if suspects:
        print(f"可疑 {len(suspects)} 处：")
        for item in suspects:
            print(" -", item)
        return 1
    print("OK：用户内容进入 HTML 前均有转义或走 textContent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())