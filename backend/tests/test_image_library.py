"""Picking an image for a reply, from a library the operator curated.

The design turns on one decision: the assistant may only send an image the user
uploaded *and described*. That makes the library a whitelist rather than a
search index — a fact worth stating because every relaxation of it ("also use
images people sent me") is how one person's photo ends up in another person's
chat.

What this file pins:

* a library entry needs a description before it can be chosen; an undescribed
  upload is not a candidate, because the model would be matching against
  nothing;
* the chosen image must be one returned by the search — a model that invents an
  id sends nothing, not a wrong picture;
* "no image fits" is a normal outcome and must not fail the reply;
* the library is per account.
"""

import uuid

import pytest


@pytest.fixture(autouse=True)
def _schema(alembic_runner):
    alembic_runner.upgrade("head")


@pytest.fixture
def client(alembic_runner):
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app()) as test_client:
        yield test_client


def _user() -> int:
    from app.db import SessionLocal
    from app.models.user import User

    with SessionLocal() as session:
        user = User(email=f"lib-{uuid.uuid4().hex}@example.com")
        session.add(user)
        session.commit()
        return user.id


def _entry(user_id: int, description: str | None, *, enabled: bool = True) -> int:
    from app.db import SessionLocal
    from app.models.image_asset import ImageAsset

    with SessionLocal() as session:
        asset = ImageAsset(
            user_id=user_id,
            description=description,
            media_bucket="bucket",
            media_key=f"lib/{uuid.uuid4().hex}.jpg",
            media_type="image/jpeg",
            enabled=enabled,
        )
        session.add(asset)
        session.commit()
        return asset.id


def test_an_undescribed_upload_is_not_a_candidate():
    """The model matches against descriptions; an entry without one gives it
    nothing to match and must not be offered."""
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    described = _entry(user_id, "发货单模板")
    _entry(user_id, None)

    with SessionLocal() as session:
        candidates = image_library.candidates(session, user_id)

    assert [c.id for c in candidates] == [described]


def test_a_disabled_entry_is_not_a_candidate():
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    keep = _entry(user_id, "价格表")
    _entry(user_id, "旧价格表", enabled=False)

    with SessionLocal() as session:
        assert [c.id for c in image_library.candidates(session, user_id)] == [keep]


def test_another_accounts_library_is_invisible():
    from app import image_library
    from app.db import SessionLocal

    mine = _user()
    _entry(mine, "我的图")
    theirs = _user()
    _entry(theirs, "别人的图")

    with SessionLocal() as session:
        assert len(image_library.candidates(session, mine)) == 1
        assert len(image_library.candidates(session, theirs)) == 1


def test_choosing_an_id_outside_the_candidates_sends_nothing():
    """A model that invents an id must produce no image, never a wrong one."""
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    _entry(user_id, "发货单")

    with SessionLocal() as session:
        picked = image_library.pick(session, user_id, [999_999])

    assert picked is None


def test_choosing_a_valid_id_returns_that_entry():
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    target = _entry(user_id, "退款流程图")

    with SessionLocal() as session:
        picked = image_library.pick(session, user_id, [target])

    assert picked is not None
    assert picked.id == target


def test_no_choice_is_a_normal_outcome():
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    _entry(user_id, "无关的图")

    with SessionLocal() as session:
        assert image_library.pick(session, user_id, []) is None


def test_an_empty_library_yields_no_candidates():
    from app import image_library
    from app.db import SessionLocal

    with SessionLocal() as session:
        assert image_library.candidates(session, _user()) == []


def test_the_choose_prompt_carries_descriptions_not_paths():
    """The model must choose by meaning; storage keys mean nothing to it and
    leaking them into a prompt is noise at best."""
    from app import image_library

    from types import SimpleNamespace

    entries = [
        SimpleNamespace(id=1, description="发货单模板"),
        SimpleNamespace(id=2, description="退款流程图"),
    ]

    prompt = image_library.build_choose_prompt("请发一下发货单", entries)

    assert "发货单模板" in prompt
    assert "退款流程图" in prompt
    assert "请发一下发货单" in prompt
    assert "lib/" not in prompt

# --------------------------------------------------------------------------
# sending an image through the gateway
# --------------------------------------------------------------------------


@pytest.fixture
def tg_gateway(monkeypatch):
    """Configure telegram so the send route does not 404 on 'not configured'."""
    from types import SimpleNamespace

    from app.api import gateways as gw
    from app.config import settings

    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_secret_token", "s", raising=False)
    monkeypatch.setattr(settings, "telegram_user_id", 1, raising=False)
    monkeypatch.setattr(settings, "telegram_source_id", None, raising=False)
    return gw


def _point_gateway_at(gw, user_id: int) -> None:
    """Make the gateway resolve to ``user_id``.

    ``_platform`` prefers the data source's owner over the setting, so the
    source row for this account is what makes the ownership check land on the
    right account.
    """
    from app.config import settings

    settings.telegram_user_id = user_id  # type: ignore[misc]


def _source(user_id: int) -> int:
    from app.db import SessionLocal
    from app.models.source import DataSource

    with SessionLocal() as session:
        src = DataSource(user_id=user_id, kind="telegram", label="T")
        session.add(src)
        session.commit()
        return src.id


def test_sending_an_asset_the_account_does_not_own_is_404(client, tg_gateway):
    mine = _user()
    theirs = _user()
    _source(mine)
    asset = _entry(theirs, "别人的图")

    response = client.post(
        f"/api/gateways/telegram/send?user_id={mine}",
        json={"to": "123", "asset_id": asset, "user_id": mine},
    )

    assert response.status_code == 404


def test_an_empty_reply_with_no_image_is_422(client, tg_gateway):
    user_id = _user()
    _source(user_id)

    response = client.post(
        f"/api/gateways/telegram/send?user_id={user_id}",
        json={"to": "123", "text": "  "},
    )

    assert response.status_code == 422


def test_a_text_only_reply_still_works(client, tg_gateway, monkeypatch):
    """Adding the image path must not break the ordinary one."""
    from app.gateways import telegram

    user_id = _user()
    _source(user_id)
    calls = []
    monkeypatch.setattr(
        telegram, "send_text", lambda to, text: calls.append((to, text)) or {"ok": True}
    )

    response = client.post(
        f"/api/gateways/telegram/send?user_id={user_id}",
        json={"to": "123", "text": "你好"},
    )

    assert response.status_code == 200
    assert calls == [("123", "你好")]


def test_an_image_reply_calls_the_photo_sender(client, tg_gateway, monkeypatch):
    from app import media_store
    from app.gateways import telegram

    user_id = _user()
    _source(user_id)
    asset = _entry(user_id, "发货单")
    monkeypatch.setattr(media_store, "fetch_media", lambda b, k: b"\xff\xd8img")
    calls = []
    monkeypatch.setattr(
        telegram,
        "send_photo",
        lambda to, image, caption="": calls.append((to, len(image), caption)) or {},
    )

    response = client.post(
        f"/api/gateways/telegram/send?user_id={user_id}",
        json={"to": "123", "text": "这是发货单", "asset_id": asset, "user_id": user_id},
    )

    assert response.status_code == 200
    assert calls == [("123", 5, "这是发货单")]


# --------------------------------------------------------------------------
# the auto-reply path may attach an image
# --------------------------------------------------------------------------


def test_the_chooser_is_not_asked_when_the_library_is_empty(monkeypatch):
    """An empty library means an extra model call that can only say null.
    Skipping it keeps a deployment with no images exactly as cheap as before."""
    from app import image_library
    from app.db import SessionLocal

    calls = []
    monkeypatch.setattr(
        image_library,
        "build_choose_prompt",
        lambda m, e: calls.append(1) or "x",
    )

    with SessionLocal() as session:
        picked = image_library.choose_for_reply(session, _user(), "发我发票", caller=None)

    assert picked is None
    assert calls == []


def test_the_chooser_returns_none_when_the_model_says_null(monkeypatch):
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    _entry(user_id, "发票模板")
    monkeypatch.setattr(
        image_library, "_ask", lambda system, user, user_id: '{"asset_id": null}'
    )

    with SessionLocal() as session:
        assert image_library.choose_for_reply(session, user_id, "在吗") is None


def test_the_chooser_resolves_a_valid_id(monkeypatch):
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    target = _entry(user_id, "发票模板")
    monkeypatch.setattr(
        image_library,
        "_ask",
        lambda system, user, user_id: '{"asset_id": %d}' % target,
    )

    with SessionLocal() as session:
        picked = image_library.choose_for_reply(session, user_id, "发我发票")

    assert picked is not None and picked.id == target


def test_an_invented_id_sends_no_image(monkeypatch):
    from app import image_library
    from app.db import SessionLocal

    user_id = _user()
    _entry(user_id, "发票模板")
    monkeypatch.setattr(
        image_library, "_ask", lambda system, user, user_id: '{"asset_id": 999999}'
    )

    with SessionLocal() as session:
        assert image_library.choose_for_reply(session, user_id, "发我发票") is None


def test_a_model_failure_does_not_fail_the_reply(monkeypatch):
    """An image is an extra. A broken chooser must leave the text reply
    intact rather than losing the whole message."""
    from app import image_library
    from app.model_gateway import GatewayError
    from app.db import SessionLocal

    user_id = _user()
    _entry(user_id, "发票模板")

    def boom(system, user, user_id):
        raise GatewayError("provider down")

    monkeypatch.setattr(image_library, "_ask", boom)

    with SessionLocal() as session:
        assert image_library.choose_for_reply(session, user_id, "发我发票") is None


def test_an_image_with_no_text_is_a_valid_reply(client, tg_gateway, monkeypatch):
    """The picture can be the whole reply; requiring text would force the user
    to type something meaningless as a caption."""
    from app import media_store
    from app.gateways import telegram

    user_id = _user()
    _source(user_id)
    asset = _entry(user_id, "位置图")
    monkeypatch.setattr(media_store, "fetch_media", lambda b, k: b"\xff\xd8img")
    calls = []
    monkeypatch.setattr(
        telegram,
        "send_photo",
        lambda to, image, caption="": calls.append((to, caption)) or {},
    )

    response = client.post(
        f"/api/gateways/telegram/send?user_id={user_id}",
        json={"to": "123", "asset_id": asset, "user_id": user_id},
    )

    assert response.status_code == 200
    assert calls == [("123", "")]


def test_a_disabled_asset_is_still_sendable_by_hand(client, tg_gateway, monkeypatch):
    """Disabling means "the assistant stops choosing it", not "the operator may
    no longer send it" — the manual path is the operator's own decision."""
    from app import media_store
    from app.gateways import telegram

    user_id = _user()
    _source(user_id)
    asset = _entry(user_id, "旧价目表", enabled=False)
    monkeypatch.setattr(media_store, "fetch_media", lambda b, k: b"\xff\xd8img")
    sent = []
    monkeypatch.setattr(
        telegram, "send_photo", lambda to, image, caption="": sent.append(to) or {}
    )

    response = client.post(
        f"/api/gateways/telegram/send?user_id={user_id}",
        json={"to": "123", "asset_id": asset, "user_id": user_id},
    )

    assert response.status_code == 200
    assert sent == ["123"]
