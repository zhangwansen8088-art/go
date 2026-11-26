"""Whisper invents words when there is nothing to hear.

A sine wave — a video with a music bed and no speech, a voice note recorded in
a pocket — transcribes to "请点赞 订阅 转发 打赏 打赏" with no warning. The model
is not malfunctioning; it is doing what a language model does at the end of a
training distribution, which is to produce the most likely continuation of
"audio starts here".

That text then becomes the message's content and flows into analysis, memory
and replies. On a chat where "打赏" means money, it is worse than nothing.

Two signals catch it, both measured on this deployment:

* ``vad_filter`` — faster-whisper's voice-activity gate — returns zero segments
  for the sine wave and zero for a music-only video track.
* ``no_speech_prob`` on the fantasy segment reads 0.83 against a 0.6 threshold.

Neither alone is enough. VAD can drop a quiet real voice; ``no_speech_prob``
is a model's self-report and can be wrong. Together they are what makes
"nothing was said" a safe conclusion.
"""

import pytest

from app.asr_text import is_plausible_speech


def test_a_hallucination_over_silence_is_rejected_by_its_no_speech_probability():
    assert (
        is_plausible_speech("请点赞 订阅 转发 打赏 打赏", no_speech_prob=0.83) is False
    )


def test_real_speech_passes():
    assert (
        is_plausible_speech("明天下午三点在楼下等你", no_speech_prob=0.02) is True
    )


def test_a_short_real_utterance_is_not_punished_for_being_short():
    """ "好" or "收到" is a complete reply; length alone must not reject it."""
    assert is_plausible_speech("好", no_speech_prob=0.05) is True
    assert is_plausible_speech("收到", no_speech_prob=0.1) is True


def test_the_known_youtube_boilerplate_is_rejected_even_without_a_score():
    """The phrase Whisper produces over noise is a fixed one; a hallucination
    that arrives with no score must still be caught."""
    assert is_plausible_speech("请点赞 订阅 转发 打赏 打赏", no_speech_prob=None) is False
    assert is_plausible_speech("字幕由 Amara.org 社区提供", no_speech_prob=None) is False
    assert is_plausible_speech("Thanks for watching!", no_speech_prob=None) is False


def test_empty_is_not_speech():
    assert is_plausible_speech("", no_speech_prob=0.01) is False
    assert is_plausible_speech("   ", no_speech_prob=0.01) is False


def test_punctuation_only_is_not_speech():
    assert is_plausible_speech("。。。", no_speech_prob=0.01) is False


def test_a_repeated_phrase_is_a_looping_model_not_a_speaker():
    """Whisper repeating one clause is the classic degenerate decode."""
    assert (
        is_plausible_speech("打赏 打赏 打赏 打赏 打赏 打赏", no_speech_prob=0.2) is False
    )


def test_ordinary_repetition_in_speech_is_fine():
    """People repeat words; four is not a loop, ten is."""
    assert is_plausible_speech("对对对，就是这样", no_speech_prob=0.05) is True