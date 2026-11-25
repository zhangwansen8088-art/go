"""Long messages are clipped before they reach a model prompt."""

from datetime import datetime, timezone
from types import SimpleNamespace


def _event(content: str):
    return SimpleNamespace(
        id=1,
        sender="甲",
        content=content,
        happened_at=datetime.now(timezone.utc),
        user_id=1,
    )


def test_short_messages_are_untouched():
    from app.message_clip import clip_message

    assert clip_message("你好") == "你好"


def test_long_messages_are_clipped_with_a_marker():
    from app.message_clip import MAX_MESSAGE_CHARS, clip_message

    text = "字" * (MAX_MESSAGE_CHARS + 500)
    clipped = clip_message(text)

    assert len(clipped) < len(text)
    assert clipped.startswith("字" * 10)
    assert "截断" in clipped


def test_analysis_prompt_clips_the_message():
    from app.message_clip import MAX_MESSAGE_CHARS
    from app.super_agent.workflows.analyze_event import build_user_prompt

    prompt = build_user_prompt(_event("长" * (MAX_MESSAGE_CHARS * 2)))

    assert len(prompt) < MAX_MESSAGE_CHARS * 1.5
    assert "截断" in prompt


def test_reply_prompt_clips_the_message():
    from app.message_clip import MAX_MESSAGE_CHARS
    from app.super_agent.workflows.generate_reply import build_user_prompt

    prompt = build_user_prompt(_event("长" * (MAX_MESSAGE_CHARS * 2)), None)

    assert len(prompt) < MAX_MESSAGE_CHARS * 1.5
    assert "截断" in prompt
