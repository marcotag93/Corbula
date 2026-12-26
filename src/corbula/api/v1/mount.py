"""Mount the bookmark-folder tree as a native drive (WinFsp / FUSE)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from ...mount.backend import driver_hint
from ...mount.service import (
    MountLoopUnavailableError,
    MountNotAvailableError,
    MountService,
    MountStartTimeoutError,
    MountStatus,
)
from ..dependencies import get_mount_service, require_unlocked
from ..schemas import MountIn, MountNoticesOut, MountStatusOut

router = APIRouter(prefix="/mount", tags=["mount"])


def _to_out(view: MountStatus) -> MountStatusOut:
    return MountStatusOut(
        available=view.available, mounted=view.mounted, mountpoint=view.mountpoint
    )


@router.get("", response_model=MountStatusOut)
async def get_mount_status(
    service: MountService = Depends(get_mount_service),
) -> MountStatusOut:
    out = _to_out(service.status())
    out.default_mountpoint = await service.default_mountpoint()
    return out


@router.get(
    "/notices",
    response_model=MountNoticesOut,
    dependencies=[Depends(require_unlocked)],
)
async def get_mount_notices(
    service: MountService = Depends(get_mount_service),
) -> MountNoticesOut:
    return MountNoticesOut(notices=service.notices())


@router.get("/activity")
async def get_mount_activity(
    service: MountService = Depends(get_mount_service),
) -> dict[str, bool]:
    """Report whether the mounted drive is being actively read (auto-lock defer)."""
    return {"active": service.active()}


@router.post(
    "",
    response_model=MountStatusOut,
    dependencies=[Depends(require_unlocked)],
)
async def mount_drive(
    payload: MountIn,
    service: MountService = Depends(get_mount_service),
) -> MountStatusOut:
    try:
        view = await service.mount(payload.drive)
    except MountNotAvailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=driver_hint(),
        ) from exc
    except MountLoopUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mount runtime not ready.",
        ) from exc
    except MountStartTimeoutError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mount start timed out and was torn down.",
        ) from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _to_out(view)


@router.delete("", response_model=MountStatusOut)
async def unmount_drive(
    service: MountService = Depends(get_mount_service),
) -> MountStatusOut:
    return _to_out(await service.unmount())
