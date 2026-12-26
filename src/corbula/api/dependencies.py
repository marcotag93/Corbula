"""Shared FastAPI dependencies (singletons)."""

from __future__ import annotations

from functools import lru_cache

from fastapi import Depends, HTTPException, status

from ..config import get_settings
from ..db.session import get_database
from ..mount.service import MountService
from ..services.browse_service import BrowseService
from ..services.download_service import DownloadService
from ..services.folder_service import FolderService
from ..services.health_service import HealthService
from ..services.security_service import SecurityService
from ..services.settings_service import SettingsService
from ..services.storage_service import StorageService
from ..services.sync_service import SyncService
from ..services.tag_service import TagService
from ..services.thumbnail_cache import ThumbnailCache
from ..services.update_service import UpdateService
from ..services.upload_service import UploadService
from ..telegram.auth import AuthService
from ..telegram.readers import TelegramReader
from ..telegram.uploader import TelegramWriter


@lru_cache(maxsize=1)
def get_reader() -> TelegramReader:
    """Single shared read surface, so its message cache isn't duplicated."""
    return TelegramReader(db=get_database())


@lru_cache(maxsize=1)
def get_writer() -> TelegramWriter:
    """Single shared write surface wired to the shared reader."""
    return TelegramWriter(reader=get_reader())


@lru_cache(maxsize=1)
def get_thumbnail_cache() -> ThumbnailCache:
    settings = get_settings()
    return ThumbnailCache(
        settings.thumbs_dir,
        settings.thumbs_cache_max_bytes,
        settings.thumbs_download_concurrency,
    )


@lru_cache(maxsize=1)
def get_settings_service() -> SettingsService:
    return SettingsService(on_sync_op=lambda: get_sync_service().schedule_push())


@lru_cache(maxsize=1)
def get_security_service() -> SecurityService:
    return SecurityService(on_unlock=lambda: get_sync_service().notify_unlocked())


@lru_cache(maxsize=1)
def get_auth_service() -> AuthService:
    return AuthService(
        security_service=get_security_service(),
        reader=get_reader(),
        on_revoke=lambda: get_sync_service().cancel_scheduled(),
    )


@lru_cache(maxsize=1)
def get_folder_service() -> FolderService:
    return FolderService(on_sync_op=lambda: get_sync_service().schedule_push())


@lru_cache(maxsize=1)
def get_tag_service() -> TagService:
    return TagService(on_sync_op=lambda: get_sync_service().schedule_push())


@lru_cache(maxsize=1)
def get_browse_service() -> BrowseService:
    return BrowseService(reader=get_reader(), folders=get_folder_service(), tags=get_tag_service())


@lru_cache(maxsize=1)
def get_download_service() -> DownloadService:
    return DownloadService(reader=get_reader())


@lru_cache(maxsize=1)
def get_storage_service() -> StorageService:
    return StorageService(folders=get_folder_service(), reader=get_reader())


@lru_cache(maxsize=1)
def get_upload_service() -> UploadService:
    return UploadService(
        writer=get_writer(),
        folders=get_folder_service(),
        storage=get_storage_service(),
        reader=get_reader(),
    )


@lru_cache(maxsize=1)
def get_mount_service() -> MountService:
    return MountService(
        on_sync_op=lambda: get_sync_service().schedule_push(),
        folders=get_folder_service(),
        reader=get_reader(),
        storage=get_storage_service(),
        uploader=get_upload_service(),
    )


@lru_cache(maxsize=1)
def get_sync_service() -> SyncService:
    return SyncService(
        reader=get_reader(),
        writer=get_writer(),
        is_locked=get_security_service().is_locked,
        settings_service=get_settings_service(),
    )


@lru_cache(maxsize=1)
def get_health_service() -> HealthService:
    return HealthService(
        settings_service=get_settings_service(),
        mount=get_mount_service(),
        reader=get_reader(),
        thumbs=get_thumbnail_cache(),
    )


@lru_cache(maxsize=1)
def get_update_service() -> UpdateService:
    return UpdateService(settings=get_settings())


async def require_unlocked(
    security: SecurityService = Depends(get_security_service),
) -> None:
    """Reject requests to gated routes while a passcode-protected session is
    locked, so the client lock can't be bypassed with a direct HTTP call."""
    if await security.is_locked():
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail="App is locked")
