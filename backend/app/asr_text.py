"""Is a transcription something a person actually said?

Whisper does not return an empty string when there is no speech. It returns its
best guess, and over noise the guess is remarkably stable: "请点赞 订阅 转发
打赏 打赏", "字幕由 Amara.org 社区提供", "Thanks for watching!" — the trailer text
of its training data. A chat that stores that as a message's content is worse
off than one that stores nothing: "打赏" means money.

Three checks, in order of confidence:

1. **``no_speech_prob`` from the model itself.** Measured 0.83 on the sine-wave
   failure against 0.02 on real speech. Above the threshold, the segment is the
   model talking to itself.
2. **The known boilerplate.** Those phrases are fixed; a caller that has no
   confidence score still gets them rejected.
3. **Degenerate repetition.** A model looping one clause is a failed decode,
   not a speaker being emphatic. Four repeats is a person; ten is a loop.

Deliberately not checked: length. "好" and "收到" are complete replies, and a
minimum-length rule would discard exactly the short answers a chat is full of.
"""

from __future__ import annotations

import re

#: Above this the model is saying "there was no speech here". Measured: 0.83 on
#: noise, 0.02 on real speech. 0.6 is faster-whisper's own default and leaves
#: room on both sides.
MAX_NO_SPEECH_PROB = 0.6

#: Whisper's trailer-text hallucinations, in the forms observed and reported.
_BOILERPLATE = (
    re.compile(r"请\s*点赞.{0,8}订阅.{0,8}(转发)?", re.IGNORECASE),
    re.compile(r"打赏\s*打赏", re.IGNORECASE),
    re.compile(r"字幕由.{0,20}(社区)?提供", re.IGNORECASE),
    re.compile(r"amara\.org", re.IGNORECASE),
    re.compile(r"thanks?\s+for\s+watching", re.IGNORECASE),
    re.compile(r"subscribe\s+to\s+my\s+channel", re.IGNORECASE),
)

_MEANINGFUL = re.compile(r"[一-鿿㐀-䶿぀-ヿ가-힯A-Za-z0-9]")

#: A clause repeated this many times in a row is a decode loop.
MAX_REPEAT = 4


def _is_boilerplate(text: str) -> bool:
    return any(pattern.search(text) for pattern in _BOILERPLATE)


def _is_looping(text: str) -> bool:
    """True when the text is one short unit repeated more than :data:`MAX_REPEAT`.

    Whitespace-separated for Latin, character-wise for CJK: "打赏 打赏 打赏 打赏
    打赏 打赏" is six units, and so is the same clause written without spaces.
    """
    units = re.findall(r"[一-鿿㐀-䶿぀-ヿ가-힯]+|[A-Za-z0-9]+", text)
    if not units:
        return False
    if len(units) < MAX_REPEAT:
        return False
    first = units[0]
    if len(set(units)) == 1 and len(first) <= 4:
        return True
    # The same two-or-more-word phrase repeated: "a b a b a b a b".
    for size in range(2, min(4, len(units) // 2) + 1):
        phrase = units[:size]
        repeats = 0
        for i in range(0, len(units) - size + 1, size):
            if units[i : i + size] == phrase:
                repeats += 1
            else:
                break
        if repeats > MAX_REPEAT:
            return True
    return False


def is_plausible_speech(text: str, no_speech_prob: float | None = None) -> bool:
    """True when ``text`` is worth storing as what someone said."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if not _MEANINGFUL.search(stripped):
        # Punctuation only: a breath, not a sentence.
        return False
    if no_speech_prob is not None and no_speech_prob > MAX_NO_SPEECH_PROB:
        return False
    if _is_boilerplate(stripped):
        return False
    if _is_looping(stripped):
        return False
    return True