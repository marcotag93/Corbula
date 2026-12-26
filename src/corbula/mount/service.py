"""Mount lifecycle as an app service, sharing the running event loop.

The mount host (WinFsp / FUSE) must marshal its synchronous callbacks onto the
same asyncio loop the Telethon client lives on (a single shared client /
session). The loop is published here at FastAPI startup via
:func:`set_app_loop`, and the mount reuses the default :class:`FolderService` /
:class:`TelegramReader` singletons — so the drive and the GUI show the same
bookmark tree and share one connection.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass

from ..services.folder_service import FolderService
from ..services.settings_service import SettingsService, normalize_mountpoint
from ..services.storage_service import StorageService
from ..services.upload_service import UploadService
from ..telegram.readers import TelegramReader
from .activity import was_active_within
from .backend import backend_available
from .manager import MountManager
from .notices import drain_notices

logger = logging.getLogger(__name__)

_app_loop: asyncio.AbstractEventLoop | None = None

# Bring-up should be near-instant once the loop is free; a hang here means a
# deadlock, so fail fast instead of waiting out the bridge's 300 s timeout.
_MOUNT_START_TIMEOUT = 15.0

# A mounted drive counts as "active" (defers auto-lock)
_MOUNT_ACTIVE_WINDOW = 30.0


def set_app_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _app_loop  # noqa: PLW0603 (module-level handle to the app loop)
    _app_loop = loop


def get_app_loop() -> asyncio.AbstractEventLoop | None:
    return _app_loop


@dataclass(slots=True, frozen=True)
class MountStatus:
    available: bool  # a mount backend (WinFsp / FUSE) is installed
    mounted: bool
    mountpoint: str | None


class MountNotAvailableError(RuntimeError):
    """No mount backend (WinFsp / FUSE) is installed on this machine."""


class MountLoopUnavailableError(RuntimeError):
    """The application event loop has not been published yet."""


class MountStartTimeoutError(RuntimeError):
    """``fs.start()`` did not return within the bring-up timeout."""


class MountService:
    def __init__(
        self,
        settings: SettingsService | None = None,
        on_sync_op: Callable[[], None] | None = None,
        folders: FolderService | None = None,
        reader: TelegramReader | None = None,
        storage: StorageService | None = None,
        uploader: UploadService | None = None,
    ) -> None:
        self._settings = settings or SettingsService()
        self._on_sync_op = on_sync_op
        self._folders = folders
        self._reader = reader
        self._storage = storage
        self._uploader = uploader
        self._manager: MountManager | None = None
        self._lock = asyncio.Lock()

    def status(self) -> MountStatus:
        mounted = self._manager is not None and self._manager.is_mounted
        return MountStatus(
            available=backend_available(),
            mounted=mounted,
            mountpoint=self._manager.mountpoint if mounted and self._manager else None,
        )

    async def default_mountpoint(self) -> str:
        """The persisted (or platform-default) mountpoint, for UI prefill."""
        return await self._settings.get_mount_drive()

    async def mount(self, drive: str | None = None) -> MountStatus:
        async with self._lock:
            if not backend_available():
                raise MountNotAvailableError
            if self._manager is not None:
                if self._manager.is_mounted:
                    return self.status()
                # Backend died unexpectedly: clean up stale handles before remounting.
                stale = self._manager
                try:
                    await asyncio.to_thread(stale.unmount)
                finally:
                    self._manager = None
            loop = get_app_loop()
            if loop is None:
                raise MountLoopUnavailableError
            raw_target = (drive or await self._settings.get_mount_drive()).strip()
            target = normalize_mountpoint(raw_target)
            manager = MountManager(
                mountpoint=target,
                loop=loop,
                folders=self._folders or FolderService(on_sync_op=self._on_sync_op),
                reader=self._reader or TelegramReader(),
                uploader=self._uploader,
                storage=self._storage,
            )
            # The backend's start() blocks while the host issues callbacks that
            # marshal back onto this loop; run it off-loop so the loop stays free.
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(manager.mount), timeout=_MOUNT_START_TIMEOUT
                )
            except TimeoutError as exc:
                # Bring-up hung: tear down so no volume is left orphaned.
                await asyncio.to_thread(manager.unmount)
                raise MountStartTimeoutError from exc
            except asyncio.CancelledError:
                await asyncio.to_thread(manager.unmount)
                raise
            self._manager = manager
            await self._settings.set_mount_drive(target)
            return self.status()

    async def unmount(self) -> MountStatus:
        async with self._lock:
            manager = self._manager
            if manager is not None:
                # Cancel in-flight mount uploads before stopping the driver so
                # worker threads blocked in finalize() unwind cleanly.
                cancel_mount = getattr(self._uploader, "cancel_mount_uploads", None)
                if callable(cancel_mount):
                    try:
                        await cancel_mount()
                    except Exception:
                        logger.exception("Failed to cancel active mount uploads before unmount")
                try:
                    await asyncio.to_thread(manager.unmount)
                finally:
                    self._manager = None
            return self.status()

    def active(self) -> bool:
        """True while the drive is mounted and being actively read or written,
        so the GUI defers auto-lock (which unmounts) instead of cutting off live I/O."""
        mounted = self._manager is not None and self._manager.is_mounted
        return mounted and was_active_within(_MOUNT_ACTIVE_WINDOW)

    def notices(self) -> list[str]:
        """Drain user-facing notices raised by mount callbacks (e.g. a copy was
        refused because the destination folder has no bound upload channel)."""
        return drain_notices()
