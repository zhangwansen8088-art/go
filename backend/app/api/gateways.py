"""Meta gateway webhooks: WhatsApp Cloud API and Messenger.

Two endpoints per platform:

* ``GET /api/gateways/{platform}/webhook`` — the subscription handshake Meta
  performs once. Echoes ``hub.challenge`` when ``hub.verify_token`` matches.
* ``POST /api/gateways/{platform}/webhook`` — message delivery. The body is
  authenticated with ``X-Hub-Signature-256``; a payload that fails the check
  is rejected with 403 before anything is parsed or written.

Inbound messages land on the configured user/source (``*_USER_ID`` /
``*_SOURCE_ID``) and are queued for analysis exactly like an imported file, so
replies, memories and persona distillation work with no extra wiring.

A delivery Meta retries must not duplicate events: ``external_id`` is derived
from (time, sender, text) and the database enforces uniqueness per source,
which makes every redelivery a no-op.

``POST /api/gateways/{platform}/send`` sends a chosen reply back through the
same platform. It answers 502 when the platform refuses (bad token, outside
WhatsApp's 24-hour window) so the caller can show a real error.
"""

from __future__ import annotations

import json
import logging
import uuid

import httpx

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.events import _existing_external_ids, _queue_event_analysis
from app.db import get_session
from app.gateways import meta
from app.imports.text_export import external_id_for
from app.models.event import Event
from app.models.source import DataSource
from app import asr_text, ocr_text
from app.auto_reply import queue_if_eligible
from app.notify import queue_notice

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/gateways", tags=["gateways"])

_PLATFORMS = ("whatsapp", "facebook", "telegram")

#: Marks media messages so a reader can tell them from typed text.
_IMAGE_PREFIX = "[图片] "
_AUDIO_PREFIX = "[语音] "
_VIDEO_PREFIX = "[视频] "

#: A voice note is stored and forwarded whole; the cap keeps one recording
#: from filling the request body or a thread's storage.
MAX_VOICE_BYTES = 5 * 1024 * 1024


class SendRequest(BaseModel):
    to: str
    text: str = ""
    #: A library image to attach. The text becomes its caption, and may be
    #: empty when the picture is the whole reply.
    asset_id: int | None = None
    #: Whose library the image must come from. Explicit rather than inferred
    #: from the platform's configured account: the two can disagree, and an
    #: image from the wrong account is not a thing to guess about.
    user_id: int | None = None


def _settings():
    from app.config import settings

    return settings


def _platform(
    platform: str, session: Session | None = None, settings: object | None = None
) -> dict[str, object]:
    """Effective config for one platform; 404 when nothing is configured.

    Credentials come from :func:`app.channels.effective`: the owning account's
    row when there is one, `.env` otherwise.

    **The data source decides the account.** ``*_USER_ID`` only chooses the
    owner when a source is first created; once a source exists its ``user_id``
    is the truth, because every event, memory and reply is filed under
    ``event.user_id`` and a mismatch files one person's conversation under
    another's account — silently, with no error anywhere. The deployed data has
    exactly this shape (Telegram sources owned by account 1, ``TELEGRAM_USER_ID``
    saying 2), so trusting the setting here would re-file every Telegram
    message.
    """
    if platform not in _PLATFORMS:
        raise HTTPException(status_code=404, detail="unknown gateway")

    from app import channels
    from app.models.source import DataSource

    settings = settings or _settings()
    channel = (
        channels.effective(session, None, platform, settings)
        if session is None
        else channels.effective_for_webhook(session, platform, settings)
    )

    source_id = channel.source_id or getattr(
        settings, channels.ENV_SOURCE[platform], None
    )
    user_id = channel.user_id
    if session is not None and source_id:
        source = session.get(DataSource, source_id)
        if source is not None:
            # The source's owner wins over the configured account.
            user_id = source.user_id

    kind = "telegram" if platform == "telegram" else "meta"
    conf = {
        "kind": kind,
        "app_secret": channel.fields.get("app_secret"),
        "verify_token": channel.fields.get("secret_token")
        if platform == "telegram"
        else channel.fields.get("verify_token"),
        "user_id": user_id,
        "source_id": source_id,
    }
    if not channel.configured:
        raise HTTPException(status_code=404, detail="gateway not configured")
    return conf


def _download_media(platform: str, message: meta.InboundMessage) -> bytes | None:
    if message.media_id:
        if platform == "telegram":
            from app.gateways import telegram

            return telegram.fetch_file(message.media_id)
        return meta.fetch_whatsapp_media(message.media_id)
    if message.media_url:
        return meta.fetch_media_url(message.media_url)
    return None


def _transcribe_media(
    platform: str, message: meta.InboundMessage
) -> tuple[str, str, bytes, str] | None:
    """``(prefix, text, raw_bytes, content_type)`` for one media message.

    ``None`` when the message must be skipped: no sidecar configured, download
    failed, or the sidecar produced nothing.

    The raw bytes come back with the text so the caller can keep the original
    in object storage. Reading it once matters: a second download is both slow
    and a second chance for the platform to hand us something different.
    """
    from app import asr, ocr

    if message.kind == "image":
        if not ocr.is_enabled():
            return None
        image = _download_media(platform, message)
        if not image:
            return None
        result = ocr.recognize_with_confidence(image)
        text, confidences = result if result else (None, [])
        if not ocr_text.is_acceptable(text or "", confidences):
            # The engine returns confident marks for a picture of a face or a
            # curtain; storing those as content poisons everything downstream.
            # Keep the file, say plainly that nothing was readable.
            logger.info(
                "gateway %s: image had no readable text; storing a placeholder",
                platform,
            )
            return (
                _IMAGE_PREFIX,
                ocr_text.placeholder(),
                image,
                _content_type(message, "image/jpeg"),
            )
        return (_IMAGE_PREFIX, text, image, _content_type(message, "image/jpeg"))
    if message.kind == "audio":
        if not asr.is_enabled():
            return None
        audio = _download_media(platform, message)
        if not audio:
            return None
        result = asr.transcribe_with_score(audio)
        text, no_speech = result if result else ("", None)
        if not asr_text.is_plausible_speech(text or "", no_speech):
            # Whisper does not return empty over silence; it returns trailer
            # text ("请点赞 订阅 转发 打赏"). Keeping the file and dropping the
            # words is the honest outcome.
            logger.info(
                "gateway %s: voice note had no plausible speech; not stored",
                platform,
            )
            return None
        return (_AUDIO_PREFIX, text, audio, _content_type(message, "audio/ogg"))
    if message.kind == "video":
        from app import video

        if not video.is_enabled():
            return None
        blob = _download_media(platform, message)
        if not blob:
            return None
        reading = video.read(blob)
        if reading is None:
            # The file is worth keeping even when nothing could be read out of
            # it, so this is not a "skip the message" case: the caller stores
            # it with a placeholder line instead of derived text.
            # Kept, but honest about it: the file is stored, the text says the
            # reading failed rather than leaving a bare prefix that reads like a
            # successful empty result.
            return (
                _VIDEO_PREFIX,
                "（画面与音频都没能识读出内容）",
                blob,
                _content_type(message, "video/mp4"),
            )
        return (_VIDEO_PREFIX, reading.text, blob, _content_type(message, "video/mp4"))
    return None


def _content_type(message: meta.InboundMessage, default: str) -> str:
    return getattr(message, "mime_type", None) or default


@router.get("/{platform}/webhook", response_class=PlainTextResponse)
def verify_webhook(
    platform: str,
    request: Request,
    hub_mode: str | None = None,
    hub_verify_token: str | None = None,
    hub_challenge: str | None = None,
    session: Session = Depends(get_session),
) -> str:
    """Meta's subscription handshake: echo the challenge, or 403."""
    conf = _platform(platform, session)
    if conf["kind"] != "meta":
        # Telegram registers its webhook with setWebhook; there is no GET
        # handshake to answer.
        raise HTTPException(status_code=404, detail="no handshake for this gateway")
    # Meta sends the parameters as hub.mode / hub.verify_token / hub.challenge;
    # FastAPI maps the dots away, so read them from the raw query string.
    params = request.query_params
    mode = params.get("hub.mode") or hub_mode
    token = params.get("hub.verify_token") or hub_verify_token
    challenge = params.get("hub.challenge") or hub_challenge
    if mode != "subscribe" or token != conf["verify_token"]:
        raise HTTPException(status_code=403, detail="verification failed")
    return challenge or ""


@router.post("/{platform}/webhook")
async def receive_webhook(
    platform: str,
    request: Request,
    session: Session = Depends(get_session),
) -> dict[str, int]:
    """Accept a delivery: verify the signature, store new messages, queue them."""
    conf = _platform(platform, session)
    raw = await request.body()
    if conf["kind"] == "telegram":
        from app.gateways import telegram

        if not telegram.verify_secret(
            request.headers.get("x-telegram-bot-api-secret-token"),
            str(conf["verify_token"] or ""),
        ):
            raise HTTPException(status_code=403, detail="invalid secret")
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            payload = None
        messages = (
            telegram.parse_update(payload) if isinstance(payload, dict) else []
        )
    else:
        signature = request.headers.get("x-hub-signature-256")
        if not meta.verify_signature(raw, signature, str(conf["app_secret"])):
            raise HTTPException(status_code=403, detail="invalid signature")
        messages = meta.parse_payload(platform, raw)
    if not messages:
        # Without this line, "200 with nothing stored" is indistinguishable
        # from "nothing ever arrived" when debugging a live gateway.
        logger.info("gateway %s delivery ignored: no parseable messages", platform)
        return {"received": 0, "imported": 0}

    source_id = conf["source_id"]
    source = session.get(DataSource, source_id) if source_id else None
    if source is None:
        # Nothing to attach messages to; 500 is right because this is a
        # deployment misconfiguration, not a client error.
        raise HTTPException(status_code=500, detail="gateway source is not configured")

    parsed: list[tuple[meta.InboundMessage, str, str, bytes | None, str | None]] = []
    for message in messages:
        text = message.text
        media_bytes: bytes | None = None
        media_type: str | None = None
        if message.kind in ("image", "audio", "video"):
            transcribed = _transcribe_media(platform, message)
            if not transcribed:
                logger.info(
                    "gateway %s: %s message skipped (no sidecar, download or text)",
                    platform,
                    message.kind,
                )
                continue
            prefix, body, media_bytes, media_type = transcribed
            text = prefix + body
        if not text:
            # A sticker, a document, a location pin: received, but nothing this
            # system stores as a message. Saying so keeps "no event imported"
            # distinguishable from "the delivery never arrived".
            logger.info(
                "gateway %s: %s message has no storable content; not imported",
                platform,
                message.kind or "unknown",
            )
            continue
        parsed.append(
            (
                message,
                text,
                external_id_for(
                    message.happened_at,
                    # A group message is identified by speaker *and* group: the
                    # same person saying the same thing in two chats, or in a
                    # chat and a DM, are different messages.
                    (
                        f"{message.sender_id}@{message.chat_id}"
                        if message.chat_id
                        else message.sender_id
                    ),
                    text,
                ),
                media_bytes,
                media_type,
            )
        )
    existing = _existing_external_ids(
        session, source.id, {external_id for _, _, external_id, _, _ in parsed}
    )
    imported = 0
    seen: set[str] = set(existing)
    for message, text, external_id, media_bytes, media_type in parsed:
        if external_id in seen:
            continue
        seen.add(external_id)
        event = Event(
            user_id=source.user_id,
            source_id=source.id,
            sender=message.sender_id,
            sender_name=message.sender_name,
            chat_id=message.chat_id,
            chat_title=message.chat_title,
            content=text,
            happened_at=message.happened_at,
            external_id=external_id,
            status="received",
        )
        # Resolve the sender to a known contact now, so the message and any
        # memory learned from it line up from the first day of a contact's life.
        # A private stranger gets a contact on this first message; a group
        # speaker does not (resolve returns None for a chat message).
        from app.contacts import contact_for_event_or_create

        event.contact_id = contact_for_event_or_create(session, event)
        if media_bytes:
            from app import media_store

            ref = media_store.put_media(
                source.user_id, external_id, media_bytes, media_type or ""
            )
            if ref is not None:
                event.media_bucket = ref.bucket
                event.media_key = ref.key
                event.media_type = ref.content_type
                event.media_size = ref.size
        session.add(event)
        session.flush()
        # A group message is stored but not analysed unless the operator turned
        # that on: a room is not a person, and the analysis (and any memory it
        # leads to) would have nobody to belong to.
        if not event.chat_id or _settings().ingest_group_messages:
            _queue_event_analysis(session, event)
        else:
            logger.info(
                "gateway %s: group message stored without analysis (chat_id=%s)",
                platform,
                event.chat_id,
            )
        queue_notice(session, event, platform)
        # Reads a level the operator set; queues nothing unless it is >= 1.
        queue_if_eligible(session, event)
        imported += 1
    session.commit()

    logger.info(
        "gateway %s delivery: received=%d imported=%d",
        platform,
        len(messages),
        imported,
    )
    return {"received": len(messages), "imported": imported}


@router.post("/{platform}/send")
def send_message(
    platform: str,
    body: SendRequest,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Send one message back to the platform: text, or a library image with
    the text as its caption."""
    guard_conf = _platform(platform)
    text = body.text.strip()
    to = body.to.strip()
    if not to or (not text and body.asset_id is None):
        raise HTTPException(
            status_code=422,
            detail="to is required, and so is either text or an image",
        )
    image: bytes | None = None
    if body.asset_id is not None:
        from app import image_library, media_store
        from app.models.image_asset import ImageAsset

        # Ownership is checked against the named account, never trusted from
        # the id alone: an asset id is an integer and integers are guessable.
        owner_id = body.user_id if body.user_id is not None else guard_conf["user_id"]
        asset = session.get(ImageAsset, body.asset_id)
        if asset is None or asset.user_id != owner_id:
            raise HTTPException(status_code=404, detail="image not found")
        image = media_store.fetch_media(asset.media_bucket, asset.media_key)
        if image is None:
            raise HTTPException(status_code=404, detail="image file is not available")

    try:
        # Which number and token to send through is the account's decision, not
        # the deployment's: a channel configured in the console must send
        # through the number it names, or receiving and sending disagree.
        # The caller's user_id wins — the console names the account whose
        # channel it just configured.
        owner = body.user_id if body.user_id is not None else guard_conf.get("user_id")
        acct = meta.account_for(session, owner, platform)
        if image is not None:
            if platform == "telegram":
                from app.gateways import telegram

                result = telegram.send_photo(to, image, text)
            elif platform == "whatsapp":
                result = meta.send_whatsapp_photo(to, image, text, account=acct)
            else:
                result = meta.send_messenger_photo(to, image, text, account=acct)
        elif platform == "whatsapp":
            result = meta.send_whatsapp(to, text, account=acct)
        elif platform == "telegram":
            from app.gateways import telegram

            result = telegram.send_text(to, text)
        else:
            result = meta.send_messenger(to, text, account=acct)
    except RuntimeError as exc:
        # The attempt is recorded even though nothing went out: the thread
        # reads this table for our half of the conversation, and a send that
        # left no row would look to the operator exactly like one that was
        # never tried.
        _record_send(
            session, body, platform, to, text, status="failed", error=str(exc)
        )
        raise HTTPException(status_code=502, detail=str(exc)) from None
    _record_send(
        session,
        body,
        platform,
        to,
        text,
        status="sent",
        image=image,
        image_type=_image_content_type(image) if image else "image/png",
    )
    return {"sent": True, "platform": platform, "result": result}


@router.post("/{platform}/send-voice")
async def send_voice(
    platform: str,
    to: str = Form(...),
    user_id: int | None = Form(None),
    voice: UploadFile = File(...),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Send a voice note recorded in the console.

    The browser records in whatever its MediaRecorder supports (usually WebM or
    Ogg). Telegram's voice bubble needs OGG/OPUS, so the bytes are passed
    through as recorded and Telegram decides — it accepts Ogg directly and
    voices sent as other containers land as audio files rather than bubbles.
    The frontend prefers Ogg when the browser can produce it.

    WhatsApp and Messenger cannot be given a voice note by this client: both
    would need an upload-then-reference flow this codebase does not have for
    audio. That is refused with a 501 rather than silently dropping the audio
    and answering 200.
    """
    guard_conf = _platform(platform)

    blob = await voice.read()
    if not blob:
        raise HTTPException(status_code=422, detail="the recording is empty")
    if len(blob) > MAX_VOICE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"recording is larger than {MAX_VOICE_BYTES // (1024 * 1024)}MB",
        )

    owner = user_id if user_id is not None else guard_conf["user_id"]
    body = SendRequest(to=to, text="", user_id=owner)

    # Each platform plays a different container:
    #   Telegram  → OGG/OPUS, rendered as a voice bubble
    #   WhatsApp  → OGG/OPUS is what its own voice notes are; MP3 arrives as an
    #               audio file with a play icon. Ogg is tried first, MP3 kept
    #               as the fallback that is known to deliver.
    #   Messenger → MP3/AAC family
    # Converting is not fatal: the original still sends.
    if platform == "whatsapp":
        attempts: list[tuple[bytes, str]] = []
        for want in ("ogg", "mp3"):
            converted = _transcode_voice(blob, want)
            if converted is not None:
                attempts.append((converted, _voice_mime(converted, want)))
        if not attempts:
            attempts.append((blob, "audio/webm"))
    else:
        fmt = "ogg" if platform == "telegram" else "mp3"
        converted = _transcode_voice(blob, fmt)
        send_bytes = converted if converted is not None else blob
        attempts = [(send_bytes, _voice_mime(send_bytes, fmt))]

    try:
        acct = meta.account_for(session, owner, platform)
        if platform == "telegram":
            from app.gateways import telegram

            send_bytes, media_type = attempts[0]
            result = telegram.send_voice(to.strip(), send_bytes)
        elif platform == "whatsapp":
            result = None
            last: Exception | None = None
            for payload, mime in attempts:
                try:
                    result = meta.send_whatsapp_voice(
                        to.strip(), payload, mime, account=acct
                    )
                    send_bytes, media_type = payload, mime
                    break
                except RuntimeError as exc:
                    # Ogg refused: the MP3 next in the list still delivers.
                    logger.info("whatsapp voice as %s refused: %s", mime, exc)
                    last = exc
            if result is None:
                raise last or RuntimeError("no audio format could be sent")
        else:
            send_bytes, media_type = attempts[0]
            result = meta.send_messenger_voice(
                to.strip(), send_bytes, media_type, account=acct
            )
    except RuntimeError as exc:
        # The placeholder is passed here too: a failed voice note that records
        # itself as "（图片）" tells the reader the wrong thing about what they
        # tried to send.
        _record_send(
            session,
            body,
            platform,
            to.strip(),
            "（语音）",
            status="failed",
            error=str(exc),
        )
        raise HTTPException(status_code=502, detail=str(exc)) from None

    _record_send(
        session,
        body,
        platform,
        to.strip(),
        "（语音）",
        status="sent",
        image=send_bytes,
        image_type=media_type,
    )
    return {"sent": True, "platform": platform, "result": result}


#: What each requested format looks like on the wire. The container is decided
#: by the signature, not by what was asked for: a conversion that silently
#: produced something else would otherwise be labelled with the wrong type.
_FORMAT_MAGIC = {
    "ogg": (b"OggS", "audio/ogg"),
    "mp3": (b"ID3", "audio/mpeg"),
}


def _voice_mime(payload: bytes, fmt: str) -> str:
    magic, mime = _FORMAT_MAGIC[fmt]
    if payload.startswith(magic):
        return mime
    if fmt == "mp3" and payload[:1] == b"\xff":
        return "audio/mpeg"  # MP3 without an ID3 tag
    # Conversion did not produce the requested container; the bytes are what
    # the browser recorded, so name what they actually are.
    return "audio/webm"


def _transcode_voice(blob: bytes, fmt: str) -> bytes | None:
    """The recording in the requested container, or ``None`` to send as-is.

    The api image carries no ffmpeg; the video sidecar does, and already exists
    for video. Asking it keeps a second copy of ffmpeg out of the api image and
    costs one HTTP call. Unreachable sidecar, a refusal, or input already in the
    requested container all fall back to the original bytes.
    """
    from app.config import settings

    base = getattr(settings, "video_base_url", None)
    if not base:
        return None
    magic = _FORMAT_MAGIC[fmt][0]
    if blob.startswith(magic):
        return None  # already the target container

    try:
        response = httpx.post(
            base.rstrip("/") + "/transcode-voice?format=" + fmt,
            content=blob,
            headers={"Content-Type": "application/octet-stream"},
            timeout=60.0,
        )
    except httpx.HTTPError as exc:
        logger.warning("voice transcode unreachable: %s", exc)
        return None

    if response.status_code >= 400:
        logger.warning("voice transcode returned %s", response.status_code)
        return None
    out = response.content
    if not out or not out.startswith(magic):
        # The sidecar answers 200 with a JSON refusal when it cannot convert.
        logger.info("voice transcode did not produce %s; sending as recorded", fmt)
        return None
    return out


def _image_content_type(image: bytes | None) -> str:
    """What the library asset declared, read back off the bytes.

    A wrong content type makes the browser refuse to render the picture, and
    the library stores only a MIME string — so it is sniffed from the file
    itself rather than trusted from a column that could disagree with it.
    """
    if not image:
        return "image/png"
    if image.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image[:4] == b"RIFF" and image[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _record_send(
    session: Session,
    body: SendRequest,
    platform: str,
    to: str,
    text: str,
    *,
    status: str,
    error: str | None = None,
    image: bytes | None = None,
    image_type: str = "image/png",
) -> None:
    """Write the outbound row the conversation thread reads back.

    The automatic and draft paths already do this; the hand-send path did not,
    which is why a message typed into the console vanished on reload. The
    account is ``body.user_id`` when the caller named one (the console does),
    else the account the gateway is configured for — the same resolution the
    send itself used.

    When the message carried a picture its bytes are copied into storage and
    referenced here. The copy is deliberate: the library entry can be removed
    afterwards, and a delivered message should keep showing what it sent.
    A storage failure leaves the reference empty rather than failing the send —
    the message itself already went out.
    """
    from app import media_store
    from app.models.outbound_message import OutboundMessage

    user_id = body.user_id if body.user_id is not None else _settings().telegram_user_id
    if not user_id:
        # No account to file it under; the send already happened, so a failure
        # to record must not fail the request. Say so and move on.
        logger.warning(
            "gateway %s: sent to %s but no user_id to record it under",
            platform,
            to,
        )
        return

    ref = None
    if image:
        ref = media_store.put_media(
            int(user_id), f"sent-{uuid.uuid4().hex}", image, image_type
        )
        if ref is None:
            logger.warning(
                "gateway %s: picture to %s could not be stored; the message was sent",
                platform,
                to,
            )

    row = OutboundMessage(
        user_id=int(user_id),
        platform=platform,
        to_handle=to,
        content=text or "（图片）",
        status=status,
        error=error[:500] if error else None,
        media_bucket=ref.bucket if ref else None,
        media_key=ref.key if ref else None,
        media_type=ref.content_type if ref else None,
    )
    session.add(row)
    session.commit()
    logger.info(
        "gateway %s: hand-sent %s chars to %s (%s)", platform, len(text), to, status
    )
