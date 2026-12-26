"""Thumbnail proxy — caches small previews on disk."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from ...services.thumbnail_cache import ThumbnailCache, detect_image_media_type
from ...telegram.readers import TelegramReader
from ..dependencies import get_reader, get_thumbnail_cache

router = APIRouter(prefix="/thumbs", tags=["thumbs"])

# Thumbnails are immutable per (chat, msg), so let the webview cache them hard
# and skip revalidation. FileResponse still emits its own ETag/Last-Modified.
_CACHE_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable"}


@router.get("/{chat_id}/{message_id}")
async def get_thumb(
    chat_id: int,
    message_id: int,
    reader: TelegramReader = Depends(get_reader),
    cache: ThumbnailCache = Depends(get_thumbnail_cache),
) -> FileResponse:
    async def _download(dest: Path) -> Path | None:
        return await reader.download_thumb(chat_id, message_id, dest)

    dest = await cache.get_or_download(chat_id, message_id, _download)
    if dest is None:
        raise HTTPException(status_code=404, detail="No thumbnail")
    return FileResponse(dest, media_type=detect_image_media_type(dest), headers=_CACHE_HEADERS)
