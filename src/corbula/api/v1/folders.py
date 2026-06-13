"""Virtual folder CRUD + item links."""

from __future__ import annotations

import logging
import os
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status

from ...services import revision
from ...services.browse_service import BrowseService
from ...services.folder_service import (
    FolderService,
    FolderSnapshotDTO,
    LibraryExportDTO,
    RemovedItemDTO,
    SnapshotFolderDTO,
)
from ...services.sync_service import SyncService
from ...services.upload_service import (
    FileTooLargeError,
    StorageLimitExceededError,
    UploadChannelNotSetError,
    UploadService,
    upload_progress,
)
from ..dependencies import (
    get_browse_service,
    get_folder_service,
    get_sync_service,
    get_upload_service,
)
from ..schemas import (
    FolderClearOut,
    FolderColorIn,
    FolderIn,
    FolderItemIn,
    FolderItemOut,
    FolderListingOut,
    FolderMoveIn,
    FolderOut,
    FolderRenameIn,
    FolderReorderIn,
    FolderRevisionOut,
    FolderSnapshotOut,
    FolderUploadChannelIn,
    LibraryExportOut,
    LibraryImportResultOut,
    LibrarySearchHitOut,
    LibrarySearchOut,
    MessageOut,
    RemovedItemOut,
    SnapshotFolderOut,
    UploadPathIn,
    UploadProgressOut,
    UploadResultOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/folders", tags=["folders"])


@router.get("", response_model=list[FolderOut])
async def list_folders(
    service: FolderService = Depends(get_folder_service),
) -> list[FolderOut]:
    items = await service.list_folders()
    return [FolderOut(**asdict(item)) for item in items]


@router.get("/revision", response_model=FolderRevisionOut)
async def folder_revision() -> FolderRevisionOut:
    """Cheap change token, bumped on every folder/item mutation (GUI or mount).
    Clients poll this and skip the full folder/items fetch when it's unchanged."""
    return FolderRevisionOut(revision=revision.current())


@router.get("/search", response_model=LibrarySearchOut)
async def search_library(
    q: str = Query("", max_length=256),
    kind: list[str] | None = Query(None),
    min_size: int | None = Query(None, ge=0),
    max_size: int | None = Query(None, ge=0),
    limit: int = Query(200, ge=1, le=1000),
    service: BrowseService = Depends(get_browse_service),
) -> LibrarySearchOut:
    """Search bookmarked media across the whole library (local DB, no Telegram
    search). Declared before ``/{folder_id}`` so the literal path wins."""
    hits = await service.search_library(
        query=q, kinds=kind, min_size=min_size, max_size=max_size, limit=limit
    )
    return LibrarySearchOut(
        items=[
            LibrarySearchHitOut(message=MessageOut(**asdict(h.message)), folder_ids=h.folder_ids)
            for h in hits
        ]
    )


# Declared before "/{folder_id}" so the literal path wins over the int matcher.
@router.put("/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_folders(
    payload: FolderReorderIn,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.reorder_folders(payload.parent_id, payload.ordered_ids):
        raise HTTPException(status_code=409, detail="Invalid reorder (missing or cyclic)")


@router.post("", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
async def create_folder(
    payload: FolderIn,
    service: FolderService = Depends(get_folder_service),
) -> FolderOut:
    folder = await service.create_folder(
        name=payload.name, parent_id=payload.parent_id, icon=payload.icon
    )
    return FolderOut(**asdict(folder))


@router.patch("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def rename_folder(
    folder_id: int,
    payload: FolderRenameIn,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.rename_folder(folder_id, payload.name):
        raise HTTPException(status_code=404, detail="Folder not found")


@router.delete("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_folder(
    folder_id: int,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.delete_folder(folder_id):
        raise HTTPException(status_code=404, detail="Folder not found")


@router.patch("/{folder_id}/move", status_code=status.HTTP_204_NO_CONTENT)
async def move_folder(
    folder_id: int,
    payload: FolderMoveIn,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.move_folder(folder_id, payload.parent_id, payload.sort_order):
        raise HTTPException(status_code=409, detail="Invalid move (missing or cyclic)")


@router.put("/{folder_id}/upload-channel", status_code=status.HTTP_204_NO_CONTENT)
async def set_upload_channel(
    folder_id: int,
    payload: FolderUploadChannelIn,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.set_upload_channel(folder_id, payload.chat_id):
        raise HTTPException(status_code=404, detail="Folder not found")


@router.put("/{folder_id}/color", status_code=status.HTTP_204_NO_CONTENT)
async def set_folder_color(
    folder_id: int,
    payload: FolderColorIn,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.set_color(folder_id, payload.color):
        raise HTTPException(status_code=404, detail="Folder not found")


@router.delete("/{folder_id}/items", response_model=FolderClearOut)
async def clear_folder_items(
    folder_id: int,
    service: FolderService = Depends(get_folder_service),
) -> FolderClearOut:
    removed = await service.clear_folder_contents(folder_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    return FolderClearOut(
        removed=len(removed),
        items=[RemovedItemOut(**asdict(r)) for r in removed],
    )


@router.get("/{folder_id}/snapshot", response_model=FolderSnapshotOut)
async def snapshot_folder(
    folder_id: int,
    service: FolderService = Depends(get_folder_service),
) -> FolderSnapshotOut:
    snap = await service.snapshot_folder(folder_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    return FolderSnapshotOut(**asdict(snap))


@router.post("/restore", response_model=FolderSnapshotOut)
async def restore_folder(
    payload: FolderSnapshotOut,
    service: FolderService = Depends(get_folder_service),
) -> FolderSnapshotOut:
    snapshot = FolderSnapshotDTO(
        root_id=payload.root_id,
        folders=[SnapshotFolderDTO(**f.model_dump()) for f in payload.folders],
        items=[RemovedItemDTO(**i.model_dump()) for i in payload.items],
    )
    restored = await service.restore_folder(snapshot)
    if restored is None:
        raise HTTPException(status_code=400, detail="Invalid snapshot")
    return FolderSnapshotOut(**asdict(restored))


@router.get("/export", response_model=LibraryExportOut)
async def export_library(
    service: FolderService = Depends(get_folder_service),
) -> LibraryExportOut:
    export = await service.export_library()
    return LibraryExportOut(
        folders=[SnapshotFolderOut(**asdict(f)) for f in export.folders],
        items=[RemovedItemOut(**asdict(i)) for i in export.items],
    )


@router.post("/import", response_model=LibraryImportResultOut)
async def import_library(
    payload: LibraryExportOut,
    service: FolderService = Depends(get_folder_service),
    sync: SyncService = Depends(get_sync_service),
) -> LibraryImportResultOut:
    export = LibraryExportDTO(
        folders=[SnapshotFolderDTO(**f.model_dump()) for f in payload.folders],
        items=[RemovedItemDTO(**i.model_dump()) for i in payload.items],
    )
    folders, items = await service.import_library(export)
    # An import overwrites the whole structure: bump the sync epoch and push the
    # new tree as a snapshot so every other machine adopts it on next pull.
    if await sync.is_enabled():
        try:
            await sync.reset_epoch_and_push()
        except Exception:
            logger.warning("sync: epoch reset after import failed", exc_info=True)
    return LibraryImportResultOut(folders=folders, items=items)


@router.get("/{folder_id}/export", response_model=LibraryExportOut)
async def export_folder(
    folder_id: int,
    service: FolderService = Depends(get_folder_service),
) -> LibraryExportOut:
    export = await service.export_subtree(folder_id)
    if export is None:
        raise HTTPException(status_code=404, detail="Folder not found")
    return LibraryExportOut(
        folders=[SnapshotFolderOut(**asdict(f)) for f in export.folders],
        items=[RemovedItemOut(**asdict(i)) for i in export.items],
    )


# Declared before "/{folder_id}" so the literal path wins over the int matcher.
@router.get("/upload-progress/{token}", response_model=UploadProgressOut)
async def upload_progress_status(token: str) -> UploadProgressOut:
    sent, total = upload_progress(token)
    return UploadProgressOut(sent=sent, total=total)


async def _run_upload(
    service: UploadService,
    folder_id: int,
    src: BinaryIO,
    file_name: str,
    size: int,
    progress_token: str | None,
) -> UploadResultOut:
    if size == 0:
        raise HTTPException(status_code=400, detail="Empty file")
    try:
        result = await service.upload_to_folder(
            folder_id, src, file_name, size, progress_token=progress_token
        )
    except UploadChannelNotSetError:
        raise HTTPException(
            status_code=409, detail="No upload channel set for this folder"
        ) from None
    except FileTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from None
    except StorageLimitExceededError as exc:
        raise HTTPException(status_code=507, detail=str(exc)) from None
    return UploadResultOut(
        chat_id=result.chat_id,
        message_id=result.message_id,
        item=FolderItemOut(**asdict(result.item)) if result.item else None,
    )


@router.post(
    "/{folder_id}/upload",
    response_model=UploadResultOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_to_folder(
    folder_id: int,
    file: UploadFile = File(...),
    progress_token: str | None = Query(default=None, max_length=64),
    service: UploadService = Depends(get_upload_service),
) -> UploadResultOut:
    # Stream straight from the spooled upload (never read whole file into RAM).
    src = file.file
    src.seek(0, os.SEEK_END)
    size = src.tell()
    src.seek(0)
    return await _run_upload(
        service, folder_id, src, file.filename or "upload.bin", size, progress_token
    )


@router.post(
    "/{folder_id}/upload-path",
    response_model=UploadResultOut,
    status_code=status.HTTP_201_CREATED,
)
async def upload_path_to_folder(
    folder_id: int,
    payload: UploadPathIn,
    progress_token: str | None = Query(default=None, max_length=64),
    service: UploadService = Depends(get_upload_service),
) -> UploadResultOut:
    # The path comes from the launcher's native Open dialog (bridge
    # ``pick_file``) — the GUI uses it where the webview's own file input is
    # unreliable. The file streams from disk, never through the request body.
    src_path = Path(payload.path)
    if not src_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    size = src_path.stat().st_size
    with src_path.open("rb") as src:
        return await _run_upload(service, folder_id, src, src_path.name, size, progress_token)


@router.get("/{folder_id}", response_model=FolderListingOut)
async def folder_contents(
    folder_id: int,
    service: BrowseService = Depends(get_browse_service),
) -> FolderListingOut:
    listing = await service.list_folder_contents(folder_id)
    return FolderListingOut(
        folder_id=listing.folder_id,
        items=[MessageOut(**asdict(m)) for m in listing.items],
        missing=[FolderItemOut(**asdict(i)) for i in listing.missing],
    )


@router.post(
    "/{folder_id}/items",
    response_model=FolderItemOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_item(
    folder_id: int,
    payload: FolderItemIn,
    service: FolderService = Depends(get_folder_service),
) -> FolderItemOut:
    item = await service.link_message(
        folder_id=folder_id, chat_id=payload.chat_id, message_id=payload.message_id
    )
    if item is None:
        raise HTTPException(status_code=409, detail="Item already linked in folder")
    return FolderItemOut(**asdict(item))


@router.delete("/{folder_id}/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_item(
    folder_id: int,
    item_id: int,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.unlink_message(item_id):
        raise HTTPException(status_code=404, detail="Item not found")


@router.delete(
    "/{folder_id}/messages/{chat_id}/{message_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_item_by_ref(
    folder_id: int,
    chat_id: int,
    message_id: int,
    service: FolderService = Depends(get_folder_service),
) -> None:
    if not await service.unlink_message_by_ref(folder_id, chat_id, message_id):
        raise HTTPException(status_code=404, detail="Item not found in folder")
