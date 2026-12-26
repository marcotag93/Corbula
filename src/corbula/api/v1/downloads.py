"""Download queue endpoints."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, status

from ...mount.activity import active_upload_count
from ...services.download_service import DownloadActiveError, DownloadJob, DownloadService
from ...services.upload_service import UploadActiveError, UploadJob, UploadService
from ..dependencies import get_download_service, get_upload_service
from ..schemas import (
    DownloadIn,
    DownloadOut,
    LocalFileIn,
    LocalFileOut,
    TransferClearOut,
    TransferListOut,
    TransferOut,
)

router = APIRouter(prefix="/downloads", tags=["downloads"])
_ACTIVE_STATUSES = frozenset({"queued", "running"})


def _to_dto(job: DownloadJob) -> DownloadOut:
    return DownloadOut(
        id=job.id,
        chat_id=job.chat_id,
        message_id=job.message_id,
        dest_path=str(job.dest_path),
        status=job.status.value,
        received=job.received,
        total=job.total,
        error=job.error,
    )


def _download_to_transfer(job: DownloadJob) -> TransferOut:
    return TransferOut(
        id=job.id,
        direction="download",
        source="gui",
        name=job.dest_path.name,
        status=job.status.value,
        transferred=job.received,
        total=job.total,
        speed_bps=job.speed_bps,
        error=job.error,
        dest_path=str(job.dest_path),
        chat_id=job.chat_id,
        message_id=job.message_id,
    )


def _upload_to_transfer(job: UploadJob) -> TransferOut:
    return TransferOut(
        id=job.id,
        direction="upload",
        source="mount" if job.source == "mount" else "gui",
        name=job.file_name,
        status=job.status.value,
        transferred=job.sent,
        total=job.total,
        speed_bps=job.speed_bps,
        error=job.error,
        folder_id=job.folder_id,
        chat_id=job.chat_id,
        message_id=job.message_id,
    )


@router.post("", response_model=DownloadOut, status_code=status.HTTP_202_ACCEPTED)
async def start_download(
    payload: DownloadIn,
    service: DownloadService = Depends(get_download_service),
) -> DownloadOut:
    job = await service.start(
        chat_id=payload.chat_id,
        message_id=payload.message_id,
        file_name=payload.file_name,
    )
    return _to_dto(job)


@router.get("", response_model=list[DownloadOut])
async def list_downloads(
    service: DownloadService = Depends(get_download_service),
) -> list[DownloadOut]:
    return [_to_dto(job) for job in service.list_jobs()]


# Literal routes ("/files", "/transfers", "/uploads") must precede "/{job_id}".
@router.get("/transfers", response_model=TransferListOut)
async def list_transfers(
    downloads: DownloadService = Depends(get_download_service),
    uploads: UploadService = Depends(get_upload_service),
) -> TransferListOut:
    entries: list[tuple[int, float, TransferOut]] = []
    for djob in downloads.list_jobs():
        dto = _download_to_transfer(djob)
        entries.append((0 if dto.status in _ACTIVE_STATUSES else 1, -djob.created_at, dto))
    for ujob in uploads.list_jobs():
        dto = _upload_to_transfer(ujob)
        entries.append((0 if dto.status in _ACTIVE_STATUSES else 1, -ujob.created_at, dto))
    entries.sort(key=lambda item: (item[0], item[1]))
    items = [entry[2] for entry in entries]
    active_count = sum(1 for item in items if item.status in _ACTIVE_STATUSES)
    mount_uploads_active = max(active_upload_count(), uploads.active_mount_uploads())
    return TransferListOut(
        items=items,
        active_count=active_count,
        mount_uploads_active=mount_uploads_active,
    )


@router.delete("/transfers/finished", response_model=TransferClearOut)
async def clear_finished_transfers(
    downloads: DownloadService = Depends(get_download_service),
    uploads: UploadService = Depends(get_upload_service),
) -> TransferClearOut:
    removed = downloads.clear_finished() + uploads.clear_finished()
    return TransferClearOut(removed=removed)


@router.post("/uploads/{job_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_upload(
    job_id: str,
    uploads: UploadService = Depends(get_upload_service),
) -> None:
    if not uploads.cancel(job_id):
        raise HTTPException(status_code=404, detail="Upload job not found")


@router.delete("/uploads/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_upload(
    job_id: str,
    uploads: UploadService = Depends(get_upload_service),
) -> None:
    try:
        removed = uploads.remove(job_id)
    except UploadActiveError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if not removed:
        raise HTTPException(status_code=404, detail="Upload job not found")


@router.get("/files", response_model=list[LocalFileOut])
async def list_downloaded_files(
    service: DownloadService = Depends(get_download_service),
) -> list[LocalFileOut]:
    return [
        LocalFileOut(name=f.name, size=f.size, mtime_iso=f.mtime_iso)
        for f in await service.list_files()
    ]


@router.post("/files/open", status_code=status.HTTP_204_NO_CONTENT)
async def open_downloaded_file(
    payload: LocalFileIn,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if await service.open_local(payload.name) is None:
        raise HTTPException(status_code=404, detail="File not found")


@router.post("/files/reveal", status_code=status.HTTP_204_NO_CONTENT)
async def reveal_downloaded_file(
    payload: LocalFileIn,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if await service.reveal_local(payload.name) is None:
        raise HTTPException(status_code=404, detail="File not found")


@router.get("/{job_id}", response_model=DownloadOut)
async def get_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> DownloadOut:
    job = service.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _to_dto(job)


@router.post("/{job_id}/reveal", status_code=status.HTTP_204_NO_CONTENT)
async def reveal_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if await asyncio.to_thread(service.reveal, job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")


@router.post("/{job_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if not service.cancel(job_id):
        raise HTTPException(status_code=404, detail="Job not found")


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    try:
        removed = service.remove(job_id)
    except DownloadActiveError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if not removed:
        raise HTTPException(status_code=404, detail="Job not found")


@router.post("/{job_id}/open", status_code=status.HTTP_204_NO_CONTENT)
async def open_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if await asyncio.to_thread(service.open_file, job_id) is None:
        raise HTTPException(status_code=404, detail="File not available")
