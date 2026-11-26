"""When OCR finds nothing, say so — do not store the noise.

Tesseract on an image with no text (a photo, a screenshot of a picture) does
not return an empty string. It returns its best guess, and it is confident:
a portrait yielded ``SS ;`` with 96% confidence on individual marks. Storing
that as the message's content is worse than storing nothing, because:

* the pipeline treats it as real text — analysis, memory, and reply generation
  all read a line that means nothing;
* the user sees gibberish in their console and cannot tell it apart from a
  genuinely broken OCR.

The fix is a text-quality gate between OCR and storage: a result that is only
punctuation, single-character lines, or a handful of scattered marks is
"nothing was readable", and the message gets an honest placeholder instead.

Confidence scores are deliberately not used as the gate. On the real portrait
the marks scored 95–96%, which is exactly the case this is meant to catch.
"""

import pytest

from app.ocr_text import is_readable


@pytest.mark.parametrize(
    "noise",
    [
        "SS                  ;\nSS\nSS\n\nSS   yy :\n",
        "ae |    -\n",
        "天\n\noe\n\n}\n\na\n",
        "-一\n一\n一\n~\n",
        "   \n\n  \n",
        "",
        "a\nb\nc\n",
        "|| ||| . . .",
    ],
)
def test_noise_from_a_text_free_image_is_not_readable(noise):
    assert is_readable(noise) is False


@pytest.mark.parametrize(
    "text",
    [
        "明天下午三点在楼下等你，记得带伞",
        "Styles, scripts, and images from other files don't load in this preview.",
        "收件码 1234",
        "订单 A12345678 已发货",
        "Total: $1,234.56\nDue: 2026-11-30",
        "Please review the attached document and reply by Friday.",
    ],
)
def test_real_text_is_readable(text):
    assert is_readable(text) is True


def test_a_single_meaningful_short_line_still_counts():
    """A short but real label ("已签收") must survive the gate."""
    assert is_readable("已签收") is True


def test_one_stray_character_is_not_a_reading():
    assert is_readable("a") is False
    assert is_readable("天") is False


def test_punctuation_does_not_count_towards_the_length():
    """Thirty dots are not text, however many characters they are."""
    assert is_readable("." * 30) is False
    assert is_readable("。。。！！！，，，") is False


def test_mixed_noise_with_one_real_word_still_passes():
    """Scattered marks plus one legible word is a weak but real reading; the
    gate must not throw away the word."""
    assert is_readable("SS\n\n快递\n\n}\n") is True

# --------------------------------------------------------------------------
# the gateway applies the gate
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


def _inbound_image_message():
    from datetime import datetime, timezone

    from app.gateways.meta import InboundMessage

    return InboundMessage(
        text="",
        kind="image",
        media_id="m1",
        sender_id="1",
        happened_at=datetime.now(timezone.utc),
        platform_message_id="m1",
    )


def test_noise_is_replaced_with_a_placeholder(monkeypatch):
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-image")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda data, name="": "SS\nSS\nyy\n")

    result = gateways._transcribe_media("telegram", _inbound_image_message())

    assert result is not None
    prefix, body, blob, media_type = result
    assert prefix == "[图片] "
    assert body == "（图片里没有识别出文字）"
    # The original is still kept — only the text is replaced.
    assert blob == b"fake-image"


def test_real_text_passes_through_unchanged(monkeypatch):
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-image")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda data, name="": "收件码 1234")

    result = gateways._transcribe_media("telegram", _inbound_image_message())

    assert result is not None
    assert result[1] == "收件码 1234"


def test_an_empty_ocr_result_also_gets_the_placeholder(monkeypatch):
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-image")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda data, name="": "")

    result = gateways._transcribe_media("telegram", _inbound_image_message())
    assert result is not None
    assert result[1] == "（图片里没有识别出文字）"


# --------------------------------------------------------------------------
# the majority rule, pinned against real outputs
# --------------------------------------------------------------------------

#: Verbatim OCR output from three real messages, kept because they are the
#: cases that defeated the first version of the gate: each contains debris
#: *and* something that looks like a word, so "any wordlike line" passed them.
REAL_EVENT_3 = "ss ST 击    }                  .        |\na"
REAL_EVENT_4 = (
    "G) Styles, scripts, and images from other files don't load in this "
    "preview. A dev server can load them."
)
REAL_EVENT_16 = (
    "SS                  ;\nSS\nSS\n\nSS   yy :\n\nae |    -\n\n"
    "eat  i}  SN    人"
)


def test_a_photo_with_scattered_marks_is_not_readable():
    assert is_readable(REAL_EVENT_3) is False


def test_a_screenshot_with_real_text_is_readable():
    assert is_readable(REAL_EVENT_4) is True


def test_one_lucky_word_among_debris_is_not_enough():
    """Event 16 contains "eat" and "人"; it is still a photograph."""
    assert is_readable(REAL_EVENT_16) is False


def test_a_single_label_is_still_a_reading():
    assert is_readable("已签收") is True
