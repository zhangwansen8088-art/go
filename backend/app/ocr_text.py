"""Is an OCR result a real reading, or the engine guessing at a picture?

Tesseract never says "there is no text here". Given a portrait it returns a
handful of marks with high confidence, and storing those as the message's
content poisons everything downstream: analysis, memory and replies all treat
it as something a person wrote.

The gate below is deliberately crude and explainable. It looks for *letters* —
CJK characters, Latin letters, digits — and asks whether there are enough of
them, in a line long enough to be a word rather than a mark. Confidence is not
used: on the portrait that motivated this the marks scored 95–96%, so a
confidence threshold would have passed exactly the case it was meant to block.

Erring towards "not readable" is the safe direction. A missed line costs the
user nothing they cannot get by opening the picture; a stored line of noise
costs them trust in everything the console shows.
"""

from __future__ import annotations

import re

#: Characters that carry meaning: CJK ideographs, Latin letters (any script),
#: and digits. Punctuation, symbols and arrows are not text on their own.
_MEANINGFUL = re.compile(
    r"[一-鿿"          # CJK unified ideographs
    r"㐀-䶿"           # CJK extension A
    r"぀-ヿ"           # kana
    r"가-힯"           # hangul
    r"A-Za-z"
    r"0-9]"
)

#: A line needs at least this many meaningful characters to count as a line of
#: text rather than a stray mark. Two is enough for "已签收" or "OK"; one is
#: never enough, because every font has characters that look like noise.
MIN_LINE_CHARS = 2

#: A line that is nothing but one short token repeated — "SS", "yy", "||", or
#: the same mark over and over — is the shape a texture produces, not a word.
# Requires at least one repetition: "\\1+" not "\\1*", or every
# two-character line would match with an empty tail.
_REPEATED_TOKEN = re.compile(r"^(.{1,2})\1+$")

#: Letters that only appear as OCR debris on a picture: a bare capital pair
#: ("SS", "SE", "ST") is far more often a highlight edge than a word.
_DEBRIS_PAIR = re.compile(r"^[A-Z]{2}$")

_CJK = re.compile(r"[一-鿿㐀-䶿぀-ヿ가-힯]")


def _meaningful_chars(line: str) -> str:
    return "".join(_MEANINGFUL.findall(line))


def _line_is_wordlike(line: str) -> bool:
    """Does this line look like a word, rather than scattered marks?

    Judged on the **original** line, not on its meaningful characters merged
    together: "SS   yy :" merges to "SSyy", which looks like a word but is two
    two-letter fragments with a gap between them — exactly the pattern a
    highlight edge or a curtain fold produces.

    A line is wordlike when it has one contiguous run of meaningful characters
    that passes the length bar on its own. Two short runs separated by
    whitespace or punctuation are not a word, however many characters they add
    up to.
    """
    run = _longest_run(line)
    if len(run) < MIN_LINE_CHARS:
        return False
    if _REPEATED_TOKEN.match(run):
        return False
    if _DEBRIS_PAIR.match(run):
        return False
    if _CJK.search(run):
        return True
    return len(run) >= 3


def _longest_run(line: str) -> str:
    """The longest unbroken stretch of meaningful characters in ``line``."""
    best = ""
    current = []
    for char in line:
        if _MEANINGFUL.match(char):
            current.append(char)
        else:
            if len(current) > len(best):
                best = "".join(current)
            current = []
    if len(current) > len(best):
        best = "".join(current)
    return best


#: In a genuine reading, most non-empty lines carry words. In noise, most lines
#: are debris with the occasional accidental word ("eat", "SN") among them, so
#: a single lucky line is not enough — the file as a whole has to look like text.
MIN_WORDLIKE_SHARE = 0.5


def is_readable(text: str) -> bool:
    """True when ``text`` is worth storing as the image's content.

    Two conditions, both about the text as a whole rather than one lucky line:

    * **At least one wordlike line.** See :func:`_line_is_wordlike` — CJK at two
      characters, Latin at three, never a repeated token ("SS", "yy") and never
      a bare capital pair.
    * **Wordlike lines are at least half the non-empty lines.** Noise does throw
      up the occasional real word ("eat", "人") among its debris; requiring a
      majority is what separates "text with OCR errors" from "a picture the
      engine tried to read".

    The single-label case still passes: "已签收" on its own is one wordlike line
    and zero others, so its share is 100%.
    """
    if not text or not text.strip():
        return False

    lines = [line for line in text.splitlines() if _meaningful_chars(line)]
    if not lines:
        return False

    wordlike = [line for line in lines if _line_is_wordlike(line)]
    if not wordlike:
        return False
    return len(wordlike) / len(lines) >= MIN_WORDLIKE_SHARE


def placeholder() -> str:
    """What to store instead of noise, so the console is honest about it."""
    return "（图片里没有识别出文字）"