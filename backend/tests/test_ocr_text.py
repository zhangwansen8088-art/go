"""When OCR finds nothing, say so — do not store the noise.

Tesseract on an image with no text does not return an empty string. It returns
its best guess: a portrait yields "SS ;" with 95% confidence per mark, an
illustration yields 139 two-letter fragments. Storing either as the message's
content is worse than storing nothing, because the pipeline reads it as real
text and the user cannot tell it from a broken OCR.

The gate is measured, not guessed. On real output the two populations separate
cleanly by **word length**:

* a screenshot: mean token 3.5–4.7, several tokens of 5+ characters;
* an illustration: mean token 2.3, longest token 4.

So a reading passes when its mean token length reaches the threshold *and* it
contains at least one long word. Confidence is not used — the portrait's marks
scored 95–96%, which is the case this exists to catch.
"""

import pytest

from app.ocr_text import is_readable


#: Verbatim OCR output. The illustration is the one that defeated three earlier
#: versions of this gate: its fragments are real words ("paw", "eat", "oxy")
#: and they occupy 55% of its lines, so every line-shaped rule passed it.
ILLUSTRATION = 'ae  oe paw -  =                                      :\n7? 2 eat  ;                    y\n<                             a   »)  上         二\nSS =                                   oxy 4      ;   | ee         VA =                        Aa\nQO.          j   La Hae   AVX   |  }  ax a /      j\nS    、 二    7 a, — XS       Pix  /      <  Vey     1  y  从\n(和      二一 六  we SZ 高多党   Sa     :\n’ 人       >    Ey y=         =  {Of 了  了    op 5 AT  f >     : q   aa    -\nSS       in     | i ae 4 Jat/               é\n\\         > Se         )      “(ie         Nhs    ay!      %      )   da |\n2    5             、    . YD  VN  Hy Y,  2 i  ho   全人\n  N\\          ane <     iy   一会<    4 \\ [(f    J on i y    Mf) 多 4   \\\\         5\nee a       _~          AR) 0  NA         Ze  NS     We     em\nNT   区 |\nws >        ae  eS    \\\\ hy Ba 点         、   se\nNa =      人>  =  ~~      ——   My, A   te          7 、    <a 2) /  id                             =      :      +a\n: Nit   my  =  二   \\s YN a < pew ’      3  one   f           -\n;       .  a ~  =   |  \\    \\            -                 77  f J ia    j   =   ER\npg             <a |     a   ss \\N            Ye -\n+ & me.                            ii   Gi yg               aN\n| es ” an.”   py     4        \\   hi &       多二SN Ve  ly 他 杞           3\n      和 人 “   2s si   ‘Ss                   {  i     ny ¢ ~   4) /       / ，  1/         四        .\n“gs CaN ssS                pp aS    J ff |  7]  y               =” Beso  »   ¢\n    1985."    SS eg  >            ‘3        MS:    |    >            xi\n      -  af.  a  Ss  Cae 、          SS     Z  SS if   } ,            4 下\nSe. Oo me\n=         SSRs    A                          i  Yes      i           5     :\n:    4.      <     2           ox             Nes              .\nStee. ~      二   A          .  : pe  aN       LA GUN,              — 一站\nA     :       Seer  ek...   eae £Y,         a       Cr .\n1      、、 ™  #     a Sh.      pele    Ba\nhe a =  <<"  oem is    Ls  Oo,          局        SS\ng-* ys   ee RD Wi 海\n'

PORTRAIT = "SS                  ;\nSS\nSS\n\nSS   yy :\n\nae |    -\n\neat  i}  SN    人"

SCREENSHOT = (
    "G) Styles, scripts, and images from other files don't load in this "
    "preview. A dev server can load them."
)


@pytest.mark.parametrize("noise", [PORTRAIT, ILLUSTRATION, "ss ST 击 }  .  |\na"])
def test_debris_from_a_text_free_image_is_not_readable(noise):
    assert is_readable(noise) is False


@pytest.mark.parametrize(
    "text",
    [
        SCREENSHOT,
        "收件码 1234",
        "订单 A12345678 已发货",
        "Total: $1,234.56 Due: 2026-11-30",
        "Please review the attached document and reply by Friday.",
    ],
)
def test_real_text_is_readable(text):
    assert is_readable(text) is True


def test_a_single_short_label_survives():
    """A label is not a passage; one real word is the whole reading."""
    assert is_readable("已签收") is True
    assert is_readable("顺丰") is True


def test_empty_and_punctuation_only_are_not_readings():
    assert is_readable("") is False
    assert is_readable("   \n\n  ") is False
    assert is_readable("。，！？") is False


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
    monkeypatch.setattr(
        ocr, "recognize_with_confidence", lambda data, name="": ("SS\nSS\nyy\n", [])
    )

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
    monkeypatch.setattr(
        ocr, "recognize_with_confidence", lambda data, name="": ("收件码 1234", [95.0])
    )

    result = gateways._transcribe_media("telegram", _inbound_image_message())

    assert result is not None
    assert result[1] == "收件码 1234"


def test_an_empty_ocr_result_also_gets_the_placeholder(monkeypatch):
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"fake-image")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        ocr, "recognize_with_confidence", lambda data, name="": ("", [])
    )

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


def test_our_own_placeholder_is_not_a_reading():
    """A cleanup re-run must not decide an already-cleaned row is readable."""
    from app.ocr_text import placeholder

    assert is_readable(placeholder()) is False


# --------------------------------------------------------------------------
# confidence, borrowed from Umi-OCR's text-block pipeline
# --------------------------------------------------------------------------


def test_confidence_separates_text_from_debris():
    """Measured, not assumed.

    A generated real-text screenshot reads at median confidence 96; the
    illustration's debris reads at median 31 (max 76). The separation is wide
    enough to be a rule rather than a hunch.

    The lesson from Umi-OCR: judge the *distribution* of block confidences, not
    any single block — one lucky mark scores 95 in a photograph.
    """
    from app.ocr_text import confidence_verdict

    assert confidence_verdict([96, 97, 95, 96, 88]) is True
    assert confidence_verdict([31, 45, 60, 76, 22, 38]) is False


def test_a_few_weak_blocks_do_not_condemn_a_good_page():
    """OCR noise is uneven; the median is what carries the decision."""
    from app.ocr_text import confidence_verdict

    assert confidence_verdict([96, 94, 12, 97, 95]) is True


def test_confidence_alone_cannot_rescue_gibberish():
    """A confident wrong reading is still wrong: the length rule must agree."""
    from app.ocr_text import is_readable

    # High confidence, but the tokens are debris.
    assert is_readable("SS yy ae oe paw = - :") is False


def test_no_confidences_means_no_opinion():
    from app.ocr_text import confidence_verdict

    assert confidence_verdict([]) is None


# --------------------------------------------------------------------------
# the gateway uses confidence when the engine reports it
# --------------------------------------------------------------------------


def _img_message():
    from datetime import datetime, timezone

    from app.gateways.meta import InboundMessage

    return InboundMessage(
        text="", kind="image", media_id="m1", sender_id="1",
        happened_at=datetime.now(timezone.utc), platform_message_id="m1",
    )


def test_low_confidence_text_becomes_the_placeholder(monkeypatch):
    """High confidence is required to keep a reading, even when the words look
    plausible: a blurred screenshot can OCR into real-looking words that are
    wrong."""
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"img")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        ocr, "recognize_with_confidence",
        lambda data, name="": ("Some plausible words here today", [31.0, 45.0, 60.0]),
    )

    result = gateways._transcribe_media("telegram", _img_message())

    assert result is not None
    assert result[1] == "（图片里没有识别出文字）"


def test_high_confidence_text_is_kept(monkeypatch):
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"img")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        ocr, "recognize_with_confidence",
        lambda data, name="": ("Your order A12345678 has shipped", [96.0, 95.0, 97.0]),
    )

    result = gateways._transcribe_media("telegram", _img_message())

    assert result is not None
    assert result[1] == "Your order A12345678 has shipped"


def test_no_confidence_falls_back_to_the_shape_rules(monkeypatch):
    """An engine that cannot report confidence (macOS Vision) still works."""
    from app import ocr
    from app.api import gateways

    monkeypatch.setattr(gateways, "_download_media", lambda p, m: b"img")
    monkeypatch.setattr(ocr, "is_enabled", lambda: True)
    monkeypatch.setattr(
        ocr, "recognize_with_confidence",
        lambda data, name="": ("SS yy ae oe paw", []),
    )

    result = gateways._transcribe_media("telegram", _img_message())

    assert result is not None
    assert result[1] == "（图片里没有识别出文字）"
