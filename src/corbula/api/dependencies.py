"""Shared FastAPI dependencies (singletons)."""

from __future__ import annotations

from functools import lru_cache

from fastapi import Depends, HTTPException, status

from ..config import get_settings
from ..mount.service import MountService
from ..services.browse_service import BrowseService
from ..services.download_service import DownloadService
from ..services.folder_service import FolderService
from ..services.security_service import SecurityService
from ..services.settings_service import SettingsService
from ..services.storage_service import StorageService
from ..services.sync_service import SyncService
from ..services.thumbnail_cache import ThumbnailCache
from ..services.upload_service import UploadService
from ..telegram.auth import AuthService
from ..telegram.readers import TelegramReader


@lru_cache(maxsize=1)
def get_reader() -> TelegramReader:
    """Single shared read surface, so its message cache isn't duplicated."""
    return TelegramReader()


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
    return SettingsService()


@lru_cache(maxsize=1)
def get_security_service() -> SecurityService:
    return SecurityService()


@lru_cache(maxsize=1)
def get_auth_service() -> AuthService:
    return AuthService()


@lru_cache(maxsize=1)
def get_folder_service() -> FolderService:
    return FolderService()


@lru_cache(maxsize=1)
def get_browse_service() -> BrowseService:
    return BrowseService()


@lru_cache(maxsize=1)
def get_download_service() -> DownloadService:
    return DownloadService(reader=get_reader())


@lru_cache(maxsize=1)
def get_storage_service() -> StorageService:
    return StorageService(reader=get_reader())


@lru_cache(maxsize=1)
def get_upload_service() -> UploadService:
    return UploadService(storage=get_storage_service())


@lru_cache(maxsize=1)
def get_mount_service() -> MountService:
    return MountService()


@lru_cache(maxsize=1)
def get_sync_service() -> SyncService:
    return SyncService(reader=get_reader())


async def require_unlocked(
    security: SecurityService = Depends(get_security_service),
) -> None:
    """Reject requests to gated routes while a passcode-protected session is
    locked, so the client lock can't be bypassed with a direct HTTP call."""
    if await security.is_locked():
        raise HTTPException(status_code=status.HTTP_423_LOCKED, detail="App is locked")
