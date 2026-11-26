"""Library of images the assistant may attach to a reply.

Same access rules as every other per-account route: the caller names its
account, and another account's entry is a 404 rather than a 403.

The upload endpoint is the only place an image enters this library, and it
requires a description at the same moment. That is deliberate: an image with no
description would sit in the library unusable, and the operator would have no
way to tell why the assistant never sent it.
"""

from __future__ import annotations

import hashlib
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import auth, image_library, media_store
from app.db import get_session
from app.models.image_asset import ImageAsset

router = APIRouter(prefix="/api/image-assets", tags=["image-assets"])

#: Formats a chat platform will render. Anything else is rejected at upload
#: rather than stored and silently unsendable.
ALLOWED_TYPES = ("image/jpeg", "image/png", "image/webp")

MAX_BYTES = 10 * 1024 * 1024


class UpdateRequest(BaseModel):
    user_id: int
    description: str | None = Field(default=None, max_length=500)
    enabled: bool | None = None


def _serialize(asset: ImageAsset) -> dict[str, object]:
    return {
        "id": asset.id,
        "description": asset.description,
        "media_type": asset.media_type,
        "enabled": bool(asset.enabled),
        "created_at": asset.created_at,
        # A library image is shown to the operator, so it needs a URL; the
        # storage key itself never leaves the server.
        "url": f"/api/image-assets/{asset.id}/file",
    }


def _owned(session: Session, asset_id: int, user_id: int) -> ImageAsset:
    asset = session.get(ImageAsset, asset_id)
    if asset is None or asset.user_id != user_id:
        raise HTTPException(status_code=404, detail="image not found")
    return asset


@router.get("")
def list_assets(
    user_id: int, session: Session = Depends(get_session)
) -> list[dict[str, object]]:
    """Every entry this account uploaded, newest first — including retired ones,
    so the console can offer "enable" as well as "delete"."""
    rows = session.execute(
        select(ImageAsset)
        .where(ImageAsset.user_id == user_id)
        .order_by(ImageAsset.id.desc())
    ).scalars().all()
    return [_serialize(asset) for asset in rows]


@router.post("", status_code=201)
async def upload_asset(
    user_id: int = Form(...),
    description: str = Form(...),
    file: UploadFile = File(...),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    """Add one image, with the description that makes it usable.

    The description is required here rather than filled in later: an entry
    without one is invisible to the assistant, and an operator who uploaded it
    would have no way to know why it never gets sent.
    """
    if not media_store.is_enabled():
        raise HTTPException(
            status_code=503, detail="image storage is not configured"
        )

    cleaned = description.strip()
    if not cleaned:
        raise HTTPException(status_code=422, detail="description is required")

    content_type = (file.content_type or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(
            status_code=422,
            detail=f"image must be one of {', '.join(ALLOWED_TYPES)}",
        )

    blob = await file.read()
    if not blob:
        raise HTTPException(status_code=422, detail="file is empty")
    if len(blob) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="image is larger than 10 MB")

    # Key under the library prefix so a library image can never collide with a
    # message attachment, and so a cleanup of message media cannot take it.
    digest = hashlib.sha1(blob).hexdigest()
    key = f"u{user_id}/library/{uuid.uuid4().hex[:12]}-{digest[:12]}"
    ref = media_store.put_media(user_id, key, blob, content_type)
    if ref is None:
        raise HTTPException(status_code=503, detail="could not store the image")

    asset = ImageAsset(
        user_id=user_id,
        description=cleaned,
        media_bucket=ref.bucket,
        media_key=ref.key,
        media_type=ref.content_type,
        enabled=True,
    )
    session.add(asset)
    session.commit()
    return _serialize(asset)


@router.patch("/{asset_id}")
def update_asset(
    asset_id: int,
    body: UpdateRequest,
    session: Session = Depends(get_session),
) -> dict[str, object]:
    asset = _owned(session, asset_id, body.user_id)
    if body.description is not None:
        cleaned = body.description.strip()
        if not cleaned:
            raise HTTPException(
                status_code=422, detail="description must not be empty"
            )
        asset.description = cleaned
    if body.enabled is not None:
        asset.enabled = body.enabled
    session.commit()
    return _serialize(asset)


@router.delete("/{asset_id}")
def delete_asset(
    asset_id: int, user_id: int, session: Session = Depends(get_session)
) -> dict[str, object]:
    """Remove the entry. The stored file is left alone: deleting an operator's
    upload is not something a row deletion should do silently."""
    asset = _owned(session, asset_id, user_id)
    session.delete(asset)
    session.commit()
    return {"deleted": True, "asset_id": asset_id}


@router.get("/{asset_id}/file")
def get_asset_file(
    asset_id: int,
    user_id: int = Query(...),
    session: Session = Depends(get_session),
):
    """The picture itself, so the console can show what is in the library."""
    from fastapi import Response

    asset = _owned(session, asset_id, user_id)
    blob = media_store.fetch_media(asset.media_bucket, asset.media_key)
    if blob is None:
        raise HTTPException(status_code=404, detail="image file is not available")
    return Response(
        content=blob,
        media_type=asset.media_type,
        headers={"Cache-Control": "private, max-age=300"},
    )