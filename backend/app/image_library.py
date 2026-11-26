"""Choosing an image for a reply from the operator's library.

The rule that makes this safe to automate: **only entries the operator uploaded
and described are candidates.** That is a whitelist, not a search — every
relaxation of it, however convenient, is how an image that arrived from one
person ends up attached to a message to another.

Three properties the callers depend on:

* An entry with no ``description`` is not a candidate. The model chooses by
  reading descriptions; an undescribed picture is one it cannot reason about,
  and offering it would invite a random choice.
* :func:`pick` accepts only ids from :func:`candidates`. A model that invents an
  id sends **nothing** — never a wrong picture.
* "Nothing fits" is an ordinary outcome. A reply without an image is a normal
  reply; the image is an extra, not a requirement.
"""

from __future__ import annotations

import json
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.model_gateway import PermanentTaskError
from app.models.image_asset import ImageAsset

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你在为回复挑选配图。输入是一条聊天消息和当前可用的配图清单，"
    "每张图有一个编号和一句描述。\n"
    "\n"
    "只输出 JSON，不要解释、不要代码块：\n"
    '{"asset_id": 编号}  或  {"asset_id": null}\n'
    "\n"
    "规则：\n"
    "- 只有当消息**明确**需要一张图（要链接、要单号、要位置、要凭证、要流程）"
    "且清单里有一张明显对得上时才选；\n"
    "- 拿不准就返回 null。发错图的代价远大于不发；\n"
    "- 只能从清单里选，不得编造编号。"
)


def candidates(session: Session, user_id: int) -> list[ImageAsset]:
    """This account's usable images: enabled, described, newest first."""
    return list(
        session.execute(
            select(ImageAsset)
            .where(
                ImageAsset.user_id == user_id,
                ImageAsset.enabled.is_(True),
                ImageAsset.description.is_not(None),
                ImageAsset.description != "",
            )
            .order_by(ImageAsset.id.desc())
        ).scalars()
    )


def build_choose_prompt(message: str, entries: list[ImageAsset]) -> str:
    """The model input: the message and the library's descriptions.

    Only the description is offered. A storage key means nothing to the model,
    and putting a bucket path into a prompt is noise at best and a leak at
    worst.
    """
    lines = [f"消息：{message}", "", "可用的配图："]
    for entry in entries:
        lines.append(f"- 编号 {entry.id}：{entry.description}")
    return "\n".join(lines)


def parse_choice(content: str) -> int | None:
    """The chosen id from a model answer, or ``None`` for "no image"."""
    raw = (content or "").strip()
    if raw.startswith("```"):
        parts = raw.splitlines()
        if parts and parts[0].lstrip().startswith("```"):
            parts = parts[1:]
        if parts and parts[-1].strip() == "```":
            parts = parts[:-1]
        raw = "\n".join(parts).strip()
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PermanentTaskError("image choice response was not valid JSON") from exc
    if not isinstance(data, dict):
        raise PermanentTaskError("image choice response was not a JSON object")

    value = data.get("asset_id")
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise PermanentTaskError("image choice 'asset_id' must be an integer or null")
    return value


def _ask(system: str, user: str, user_id: int | None) -> str:
    """One model call for the choice; a seam so tests never open a socket."""
    from app import model_gateway

    return model_gateway.generate(system, user, user_id=user_id).content


def choose_for_reply(
    session: Session,
    user_id: int,
    message: str,
    *,
    caller=None,
) -> ImageAsset | None:
    """Ask the model to pick an image for this reply, or return ``None``.

    Four properties, each of which keeps a bad outcome off the wire:

    * **No library, no call.** With nothing described there is nothing to
      choose from; asking would be a model call that can only answer null.
    * **A model failure is not a reply failure.** An image is an extra; a
      provider outage must leave the text reply intact, so every error is
      swallowed and logged rather than raised.
    * **An invented id sends nothing.** :func:`pick` only accepts ids that are
      currently candidates.
    * **"Nothing fits" is ordinary.** ``{"asset_id": null}`` is the common
      answer and is not an error.
    """
    entries = candidates(session, user_id)
    if not entries:
        return None

    ask = caller or _ask
    try:
        answer = ask(SYSTEM_PROMPT, build_choose_prompt(message, entries), user_id)
    except Exception:
        logger.warning(
            "image choice failed user_id=%s; replying without an image",
            user_id,
            exc_info=True,
        )
        return None

    try:
        chosen = parse_choice(answer)
    except PermanentTaskError:
        logger.warning("image choice returned an unusable answer user_id=%s", user_id)
        return None
    if chosen is None:
        return None
    return pick(session, user_id, [chosen])


def pick(
    session: Session, user_id: int, chosen_ids: list[int]
) -> ImageAsset | None:
    """Resolve chosen ids to one of this account's usable images.

    ``chosen_ids`` is what the model proposed, taken in order. An id that is not
    in :func:`candidates` is ignored rather than trusted — the model may have
    invented it, or remembered one that has since been disabled.
    """
    if not chosen_ids:
        return None
    usable = {entry.id: entry for entry in candidates(session, user_id)}
    for asset_id in chosen_ids:
        hit = usable.get(asset_id)
        if hit is not None:
            return hit
    logger.info(
        "image choice matched nothing usable user_id=%s proposed=%s",
        user_id,
        chosen_ids,
    )
    return None