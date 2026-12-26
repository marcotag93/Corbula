"""Update check, verified in-app installer download, and release-page routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from ...services.update_service import (
    UpdateConflictError,
    UpdateError,
    UpdateIntegrityError,
    UpdateService,
    UpdateStatus,
)
from ...services.upload_service import UploadService
from ..dependencies import get_update_service, get_upload_service
from ..schemas import UpdateCheckIn, UpdateOpenReleaseOut, UpdateStatusOut

router = APIRouter(prefix="/updates", tags=["updates"])


def _to_out(status: UpdateStatus) -> UpdateStatusOut:
    return UpdateStatusOut(
        state=status.state.value,
        current_version=status.current_version,
        install_kind=status.install_kind.value,
        can_auto_update=status.can_auto_update,
        can_auto_update_reason=status.can_auto_update_reason,
        update_available=status.update_available,
        latest_version=status.latest_version,
        release_url=status.release_url,
        release_notes=status.release_notes,
        asset_name=status.asset_name,
        asset_size=status.asset_size,
        has_checksum=status.has_checksum,
        downloaded_bytes=status.downloaded_bytes,
        total_bytes=status.total_bytes,
        error=status.error,
        checked_at_iso=status.checked_at_iso,
    )


@router.get("/status", response_model=UpdateStatusOut)
async def update_status(
    service: UpdateService = Depends(get_update_service),
) -> UpdateStatusOut:
    return _to_out(service.status())


@router.post("/check", response_model=UpdateStatusOut)
async def check_for_updates(
    body: UpdateCheckIn | None = None,
    service: UpdateService = Depends(get_update_service),
) -> UpdateStatusOut:
    force = bool(body.force) if body is not None else False
    return _to_out(await service.check(force=force))


@router.post("/install", response_model=UpdateStatusOut)
async def install_update(
    service: UpdateService = Depends(get_update_service),
    upload_service: UploadService = Depends(get_upload_service),
) -> UpdateStatusOut:
    if upload_service.active_mount_uploads() > 0:
        raise HTTPException(
            status_code=409,
            detail="Finish or cancel mounted-drive uploads before updating.",
        )
    try:
        status = await service.start_install()
    except UpdateConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UpdateIntegrityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except UpdateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _to_out(status)


@router.post("/cancel", response_model=UpdateStatusOut)
async def cancel_update(
    service: UpdateService = Depends(get_update_service),
) -> UpdateStatusOut:
    return _to_out(await service.cancel_install())


@router.post("/open-release", response_model=UpdateOpenReleaseOut)
async def open_release_page(
    service: UpdateService = Depends(get_update_service),
) -> UpdateOpenReleaseOut:
    opened, url = await service.open_release_page()
    return UpdateOpenReleaseOut(opened=opened, url=url)
