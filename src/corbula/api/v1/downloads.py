"""Download queue endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from ...services.download_service import DownloadJob, DownloadService
from ..dependencies import get_download_service
from ..schemas import DownloadIn, DownloadOut, LocalFileIn, LocalFileOut

router = APIRouter(prefix="/downloads", tags=["downloads"])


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


# The "/files" routes are declared before "/{job_id}" so the literal path wins.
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
    if service.reveal(job_id) is None:
        raise HTTPException(status_code=404, detail="Job not found")


@router.post("/{job_id}/cancel", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if not service.cancel(job_id):
        raise HTTPException(status_code=404, detail="Job not found")


@router.post("/{job_id}/open", status_code=status.HTTP_204_NO_CONTENT)
async def open_download(
    job_id: str,
    service: DownloadService = Depends(get_download_service),
) -> None:
    if service.open_file(job_id) is None:
        raise HTTPException(status_code=404, detail="File not available")
