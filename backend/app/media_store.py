"""Media originals, kept in S3-compatible object storage.

The database stores only what this module returns: a bucket, a key, a content
type and a size. Nothing here ever puts bytes in Postgres, and nothing here
runs when the storage is not configured — the gateway keeps working exactly as
before, minus the original file.

Why object storage at all: OCR/ASR output is a *derived* reading of an image or
a voice note. Keeping only the text makes the reading unauditable and makes
cross-modal context ("这个" pointing at a photo) impossible later.

Keys are deterministic — ``u<user>/<yyyymm>/<sha1(external_id)>.<ext>`` — so a
redelivered webhook overwrites the same object instead of piling up copies,
and two accounts can never collide.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone

_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/amr": ".amr",
    "audio/wav": ".wav",
    "video/mp4": ".mp4",
}


@dataclass(frozen=True)
class MediaRef:
    """What the event row keeps: enough to fetch the original back."""

    bucket: str
    key: str
    content_type: str
    size: int


def _settings():
    from app.config import settings

    return settings


def is_enabled() -> bool:
    settings = _settings()
    return bool(
        settings.media_bucket
        and settings.media_endpoint
        and settings.media_access_key
        and settings.media_secret_key
    )


def _client():
    import boto3  # imported lazily: not needed when storage is off

    settings = _settings()
    return boto3.client(
        "s3",
        endpoint_url=settings.media_endpoint,
        aws_access_key_id=settings.media_access_key,
        aws_secret_access_key=settings.media_secret_key,
        region_name=settings.media_region or "us-east-1",
    )


def _extension(content_type: str) -> str:
    return _EXTENSIONS.get((content_type or "").split(";")[0].strip().lower(), ".bin")


def key_for(user_id: int, external_id: str, content_type: str) -> str:
    digest = hashlib.sha1(external_id.encode("utf-8")).hexdigest()
    month = datetime.now(timezone.utc).strftime("%Y%m")
    return f"u{user_id}/{month}/{digest}{_extension(content_type)}"


def put_media(
    user_id: int, external_id: str, data: bytes, content_type: str
) -> MediaRef | None:
    """Store one original; returns the reference to keep, or ``None``.

    Never raises: a storage failure must not fail the webhook or lose the
    message. The caller keeps the OCR/ASR text either way.
    """
    if not is_enabled() or not data:
        return None
    settings = _settings()
    key = key_for(user_id, external_id, content_type)
    try:
        _client().put_object(
            Bucket=settings.media_bucket,
            Key=key,
            Body=data,
            ContentType=content_type or "application/octet-stream",
        )
    except Exception:
        import logging

        logging.getLogger(__name__).warning(
            "media store put failed for user=%s; original not kept", user_id
        )
        return None
    return MediaRef(
        bucket=settings.media_bucket,
        key=key,
        content_type=content_type or "application/octet-stream",
        size=len(data),
    )


def ensure_bucket() -> bool:
    """Create the bucket on first use; False when storage is off or it failed.

    MinIO starts empty, and a missing bucket would make every put fail — the
    media would silently never be kept. Creating it once at API startup (and
    tolerating "already exists") removes that failure mode.
    """
    if not is_enabled():
        return False
    import logging

    settings = _settings()
    try:
        client = _client()
        existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
        if settings.media_bucket not in existing:
            client.create_bucket(Bucket=settings.media_bucket)
            logging.getLogger(__name__).info(
                "created media bucket %s", settings.media_bucket
            )
    except Exception:
        logging.getLogger(__name__).warning(
            "media bucket unavailable; originals will not be kept"
        )
        return False
    return True


def fetch_media(bucket: str, key: str) -> bytes | None:
    """Read an original back (export, manual re-processing, tests).

    ``boto3``'s ``get_object`` returns a dict whose ``["Body"]`` is the
    stream — calling ``.read()`` on the response itself is an AttributeError,
    which the broad handler here would otherwise turn into a silent ``None``.
    """
    if not is_enabled():
        return None
    try:
        response = _client().get_object(Bucket=bucket, Key=key)
        body = response["Body"]
        try:
            return body.read()
        finally:
            body.close()
    except Exception:
        import logging

        logging.getLogger(__name__).warning("media fetch failed for %s", key)
        return None
