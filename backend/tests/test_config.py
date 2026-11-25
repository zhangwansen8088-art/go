"""Settings must treat a blank env value as "unset", not as a parse error.

``.env.example`` ships lines like ``WHATSAPP_USER_ID=``; a copy of it is the
normal starting point, so an empty value may never stop the app from booting.
"""

import pytest


@pytest.fixture(autouse=True)
def _database_url_env(database_url):
    """app.config builds settings at import; the URL must exist first."""
    yield

def _settings(**env: str):
    # Imported lazily: app.config builds ``settings`` at import time, which
    # needs DATABASE_URL — the conftest fixture sets it when tests run.
    from app.config import Settings

    return Settings(database_url="postgresql+psycopg://x/y", **env)


def test_empty_optional_numbers_mean_unset():
    s = _settings(
        whatsapp_user_id="",
        whatsapp_source_id="",
        facebook_user_id="",
        facebook_source_id="",
        telegram_user_id="",
        telegram_source_id="",
        digest_user_id="",
        notify_user_id="",
        model_input_price_per_m="",
        model_output_price_per_m="",
    )

    assert s.whatsapp_user_id is None
    assert s.telegram_source_id is None
    assert s.digest_user_id is None
    assert s.notify_user_id is None
    assert s.model_input_price_per_m is None


def test_real_values_still_parse():
    s = _settings(digest_user_id="1", model_input_price_per_m="0.27")

    assert s.digest_user_id == 1
    assert s.model_input_price_per_m == 0.27


def test_blank_strings_that_are_optional_text_stay_empty():
    s = _settings(digest_chat_id="", telegram_bot_token="")

    assert s.digest_chat_id == ""
    assert s.telegram_bot_token == ""


def test_every_optional_number_tolerates_a_blank_value():
    """A regression net: adding an optional numeric setting without the blank
    guard would crash any deployment that copies .env.example."""
    from app.config import Settings

    checked = 0
    for name, field in Settings.model_fields.items():
        annotation = str(field.annotation)
        if "None" not in annotation:
            continue
        if "int" not in annotation and "float" not in annotation:
            continue
        s = _settings(**{name: ""})
        assert getattr(s, name) is None, name
        checked += 1
    assert checked >= 8


def test_every_setting_is_documented_in_env_example(database_url):
    """A setting the operator cannot discover is a setting they cannot set.

    The check is deliberately name-based: whatever a field is called, the
    example must carry a line for it (CHANGE_ME or empty is fine).
    """
    import pathlib
    import re

    from app.config import Settings

    example = pathlib.Path(__file__).resolve().parents[2] / ".env.example"
    documented = set(re.findall(r"^([A-Z0-9_]+)=", example.read_text(), re.M))
    missing = sorted(
        name for name in Settings.model_fields if name.upper() not in documented
    )
    assert missing == []
