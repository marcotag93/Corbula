"""Cross-machine structure sync: pull / push / status (local control surface).

The heavy lifting lives in :class:`SyncService`; these endpoints just drive it
and translate Telegram failures into a best-effort ``ok=false`` result rather
than a hard error, so a transient network blip never wedges the UI.
"""

from __future__ import annotations

import logging
from dataclasses import asdict

from fastapi import APIRouter, Depends

from ...services.sync_service import DEFAULT_SEGMENT_WARN_THRESHOLD, SyncService
from ..dependencies import get_sync_service
from ..schemas import (
    SyncPullOut,
    SyncPushOut,
    SyncSegmentCountOut,
    SyncSettingsIn,
    SyncStatusOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sync", tags=["sync"])


@router.get("/status", response_model=SyncStatusOut)
async def status(service: SyncService = Depends(get_sync_service)) -> SyncStatusOut:
    return SyncStatusOut(**asdict(await service.status()))


@router.put("/settings", response_model=SyncStatusOut)
async def update_settings(
    payload: SyncSettingsIn, service: SyncService = Depends(get_sync_service)
) -> SyncStatusOut:
    result, needs_snapshot = await service.set_settings(
        enabled=payload.enabled,
        device_name=payload.device_name,
        chat_id=payload.chat_id,
        warn_threshold=payload.warn_threshold,
    )
    # Seed the (possibly new) target chat with the current tree so peers can
    # adopt it — on first enable or when the target chat changed. Best-effort,
    # never blocks the toggle.
    if needs_snapshot:
        try:
            await service.push_snapshot()
        except Exception:
            logger.warning("sync: initial snapshot push failed", exc_info=True)
    return SyncStatusOut(**asdict(result))


@router.get("/segment-count", response_model=SyncSegmentCountOut)
async def segment_count(
    service: SyncService = Depends(get_sync_service),
) -> SyncSegmentCountOut:
    try:
        result = await service.segment_count()
    except Exception:  # best-effort: a transient Telegram error must not warn falsely
        logger.warning("sync segment count failed", exc_info=True)
        return SyncSegmentCountOut(
            count=0, threshold=DEFAULT_SEGMENT_WARN_THRESHOLD, over=False, chat_id=None
        )
    return SyncSegmentCountOut(**asdict(result))


@router.post("/pull", response_model=SyncPullOut)
async def pull(service: SyncService = Depends(get_sync_service)) -> SyncPullOut:
    try:
        result = await service.pull()
    except Exception as exc:  # best-effort: report, don't fail the request
        logger.warning("sync pull failed", exc_info=True)
        return SyncPullOut(ok=False, detail=str(exc))
    return SyncPullOut(
        ok=True, applied=result.applied, segments=result.segments, epoch=result.epoch
    )


@router.post("/push", response_model=SyncPushOut)
async def push(service: SyncService = Depends(get_sync_service)) -> SyncPushOut:
    try:
        result = await service.push()
    except Exception as exc:
        logger.warning("sync push failed", exc_info=True)
        return SyncPushOut(ok=False, detail=str(exc))
    return SyncPushOut(
        ok=True, pushed_ops=result.pushed_ops, segment_uploaded=result.segment_uploaded
    )
