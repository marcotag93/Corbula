"""Cross-machine structure sync: pull / push / status (local control surface).

The heavy lifting lives in :class:`SyncService`; these endpoints just drive it
and translate Telegram failures into a best-effort ``ok=false`` result rather
than a hard error, so a transient network blip never wedges the UI.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi import status as http_status

from ...services.settings_service import SettingsService
from ...services.sync_crypto import SyncDecryptionError, SyncEncryptionKeyMissingError
from ...services.sync_service import DEFAULT_SEGMENT_WARN_THRESHOLD, SyncService
from ...telegram.client import FloodWaitError
from ...telegram.readers import SYNC_CHANNEL_TITLE, ChatNotAllowedError
from ...telegram.uploader import SyncChannelCreateError
from ..dependencies import get_settings_service, get_sync_service
from ..schemas import (
    SyncAutoChannelOut,
    SyncEncryptionIn,
    SyncEpochResetOut,
    SyncPrunePlanOut,
    SyncPruneSegmentOut,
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


@router.post("/channel/auto-create", response_model=SyncAutoChannelOut)
async def auto_create_channel(
    service: SyncService = Depends(get_sync_service),
    settings: SettingsService = Depends(get_settings_service),
) -> SyncAutoChannelOut:
    try:
        chat_id, created = await service.ensure_sync_channel(hide_by_default=True)
    except SyncChannelCreateError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except FloodWaitError:
        raise
    except Exception:
        logger.warning("sync: auto-create sync channel failed", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reach Telegram to create the sync channel.",
        ) from None
    hidden_channels = await settings.get_hidden_channels()
    return SyncAutoChannelOut(
        chat_id=chat_id,
        title=SYNC_CHANNEL_TITLE,
        created=created,
        hidden=chat_id in hidden_channels,
    )


@router.put("/settings", response_model=SyncStatusOut)
async def update_settings(
    payload: SyncSettingsIn, service: SyncService = Depends(get_sync_service)
) -> SyncStatusOut:
    kwargs: dict[str, Any] = {
        "enabled": payload.enabled,
        "device_name": payload.device_name,
        "warn_threshold": payload.warn_threshold,
        "auto_gc": payload.auto_gc,
        "auto_create_channel": payload.auto_create_channel,
    }
    if "chat_id" in payload.model_fields_set:
        kwargs["chat_id"] = payload.chat_id
    try:
        result, needs_snapshot = await service.set_settings(**kwargs)
    except ChatNotAllowedError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except SyncChannelCreateError as exc:
        raise HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=str(exc)) from None
    except FloodWaitError:
        raise
    except Exception:
        logger.warning("sync: updating sync settings failed", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not verify sync channel with Telegram; sync settings unchanged.",
        ) from None
    # Pull existing remote state first (so we adopt higher epochs/tombstones),
    # then seed the target chat with the merged tree. Best-effort, never blocks.
    if needs_snapshot:
        pulled_ok = True
        try:
            await service.pull()
        except SyncDecryptionError:
            pulled_ok = False
            logger.warning("sync: initial pull failed decryption; skipping snapshot push")
        except Exception:
            pulled_ok = False
            logger.warning("sync: initial pull before snapshot failed", exc_info=True)
        if pulled_ok:
            try:
                await service.push_snapshot()
            except Exception:
                logger.warning("sync: initial snapshot push failed", exc_info=True)
        else:
            await service.cancel_scheduled(clear_error=False)
        result = await service.status()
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
        ok=True,
        applied=result.applied,
        segments=result.segments,
        epoch=result.epoch,
        changed=result.changed,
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


@router.put("/encryption", response_model=SyncStatusOut)
async def enable_encryption(
    payload: SyncEncryptionIn,
    service: SyncService = Depends(get_sync_service),
) -> SyncStatusOut:
    try:
        result = await service.configure_encryption(
            payload.passphrase, push_snapshot=payload.push_snapshot
        )
    except (ValueError, SyncDecryptionError) as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except ChatNotAllowedError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except FloodWaitError:
        raise
    except Exception:
        logger.warning("sync: encryption configuration failed", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not verify sync channel with Telegram; encryption unchanged.",
        ) from None
    return SyncStatusOut(**asdict(result))


@router.delete("/encryption", response_model=SyncStatusOut)
async def disable_encryption(
    service: SyncService = Depends(get_sync_service),
) -> SyncStatusOut:
    result = await service.disable_encryption()
    return SyncStatusOut(**asdict(result))


@router.post("/reset-epoch", response_model=SyncEpochResetOut)
async def reset_epoch(
    service: SyncService = Depends(get_sync_service),
) -> SyncEpochResetOut:
    try:
        epoch = await service.reset_epoch_and_push()
    except SyncEncryptionKeyMissingError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except ChatNotAllowedError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except FloodWaitError:
        raise
    except Exception:
        logger.warning("sync: epoch reset failed", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reach Telegram to reset the sync epoch; epoch unchanged.",
        ) from None
    return SyncEpochResetOut(ok=True, epoch=epoch)


@router.post("/prune-plan", response_model=SyncPrunePlanOut)
async def prepare_prune_plan(
    service: SyncService = Depends(get_sync_service),
) -> SyncPrunePlanOut:
    try:
        plan = await service.prepare_prune_plan()
    except (ValueError, SyncEncryptionKeyMissingError, SyncDecryptionError) as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    except ChatNotAllowedError as exc:
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    except FloodWaitError:
        raise
    except Exception:
        logger.warning("sync: preparing prune plan failed", exc_info=True)
        raise HTTPException(
            status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reach Telegram to prepare the safe prune plan.",
        ) from None
    return SyncPrunePlanOut(
        chat_id=plan.chat_id,
        checkpoint=SyncPruneSegmentOut(
            message_id=plan.checkpoint.message_id,
            file_name=plan.checkpoint.file_name,
        ),
        prunable=[
            SyncPruneSegmentOut(message_id=s.message_id, file_name=s.file_name)
            for s in plan.prunable
        ],
        total_segments=plan.total_segments,
        prunable_count=plan.prunable_count,
        encrypted=plan.encrypted,
    )
