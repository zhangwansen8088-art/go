"""Is an OCR result a real reading, or the engine guessing at a picture?

Tesseract never says "there is no text here". Given a portrait it returns a
handful of marks with high confidence; given an illustration it returns a wall
of two-letter fragments. Storing either as the message's content poisons
everything downstream — analysis, memory and replies all treat it as something
a person wrote.

The discriminating signal is **word length**, measured on real output rather
than guessed:

===============  ===========  ==================
                 mean token   tokens 5+ chars
===============  ===========  ==================
a screenshot     3.5 – 4.7    5 – 9
an illustration  2.3          0
===============  ===========  ==================

Real writing is made of words; a texture is made of marks. So a reading passes
when its mean token length reaches :data:`MIN_MEAN_TOKEN_LENGTH` **and** it has
at least one token of :data:`LONG_TOKEN` characters or more. Both checks matter:
a page of "the of and to is" would clear the mean but has no long word, and a
single lucky long word does not rescue a wall of fragments.

Confidence is deliberately not used. On the portrait that started this the
marks scored 95–96%, which is exactly the case being caught.

Erring towards "not readable" is the safe direction: a missed line costs the
user nothing they cannot get by opening the picture; a stored line of noise
costs them trust in everything the console shows.
"""

from __future__ import annotations

import re

#: Characters that carry meaning: CJK ideographs, Latin letters (any script),
#: and digits. Everything else is a separator for the purposes of counting.
_MEANINGFUL = re.compile(
    r"[一-鿿"          # CJK unified ideographs
    r"㐀-䶿"           # CJK extension A
    r"぀-ヿ"           # kana
    r"가-힯"           # hangul
    r"A-Za-z"
    r"0-9]"
)

_CJK_CHAR = re.compile(r"[一-鿿㐀-䶿぀-ヿ가-힯]")

#: Tokens shorter than this are separators' leftovers, not words — but they are
#: kept for the mean, because a wall of them is exactly the signature of noise.
_MIN_TOKEN = 2

#: Mean token length that separates text from debris. Measured: real readings
#: sit at 3.5 and above, the illustration at 2.3. 2.8 leaves room on both sides.
MIN_MEAN_TOKEN_LENGTH = 2.8

#: A real reading contains at least one word this long. In 139 noise tokens the
#: longest was four characters; every real sample had five or more.
LONG_TOKEN = 5

#: Below this many tokens the mean is too noisy to trust — a single long word
#: should not carry a mostly-empty page, and a two-character result should not
#: be judged at all.
MIN_TOKENS = 3


def _tokens(text: str) -> list[str]:
    """Runs of meaningful characters, in order."""
    return [t for t in re.split(r"[^" + _MEANINGFUL.pattern[1:-1] + r"]+", text) if len(t) >= _MIN_TOKEN]


def _stats(text: str) -> tuple[int, float, int]:
    """``(token count, mean length, longest length)``."""
    tokens = _tokens(text)
    if not tokens:
        return 0, 0.0, 0
    return len(tokens), sum(len(t) for t in tokens) / len(tokens), max(len(t) for t in tokens)


def is_readable(text: str) -> bool:
    """True when ``text`` is worth storing as the image's content."""
    if not text or not text.strip():
        return False
    if text.strip() == placeholder():
        # Our own marker is not a reading; a re-run over an already-cleaned row
        # must not flip it back to "readable" and leave the row alone by luck.
        return False

    tokens = _tokens(text)
    if not tokens:
        return False

    # One or two tokens is a label, not a passage ("已签收", "收件码 1234").
    # Judge it on the tokens themselves: nothing here is a fragment wall, so a
    # single word of real length is worth keeping.
    if len(tokens) < MIN_TOKENS:
        # CJK is dense: "顺丰" is a whole word in two characters. Latin needs
        # three ("OK" is a word too, but two random capitals are the most
        # common artifact there is, and the loss is negligible.)
        return any(
            len(t) >= 2 and _CJK_CHAR.search(t) or len(t) >= 3
            for t in tokens
        )

    count, mean, longest = _stats(text)
    return mean >= MIN_MEAN_TOKEN_LENGTH and longest >= LONG_TOKEN


#: Median block confidence below this is debris. Measured: a real-text
#: screenshot sits at 96, the illustration's fragments at 31. 70 leaves a wide
#: margin on both sides and tolerates a page with a few hard-to-read blocks.
MIN_MEDIAN_CONFIDENCE = 70.0


def confidence_verdict(confidences: list[float]) -> bool | None:
    """``True``/``False`` from Tesseract's per-block confidence, or ``None``.

    Borrowed from Umi-OCR's pipeline: it filters by the *distribution* of block
    scores, not by any single block. That distinction matters here — one mark in
    a photograph can score 95, so a per-block threshold would pass it, while
    the median of that photograph is 31.

    Returns ``None`` when there is nothing to judge, so a caller that has no
    confidence data falls back to the text-shape rules instead of guessing.
    """
    if not confidences:
        return None
    ordered = sorted(confidences)
    median = ordered[len(ordered) // 2]
    return median >= MIN_MEDIAN_CONFIDENCE


def is_acceptable(text: str, confidences: list[float]) -> bool:
    """The gate the gateway uses: confidence when reported, shape otherwise.

    Confidence is the stronger signal and wins when present. It is not a
    replacement for the shape rules: an engine that reports nothing still gets
    judged, and a page can be confidently wrong only if the words are
    plausible — which the shape rules then let through, correctly, because a
    human reading the same image would see the same words.
    """
    verdict = confidence_verdict(confidences)
    if verdict is False:
        return False
    return is_readable(text)


def placeholder() -> str:
    """What to store instead of noise, so the console is honest about it."""
    return "（图片里没有识别出文字）"
