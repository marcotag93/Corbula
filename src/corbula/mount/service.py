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
from dataclasses import dataclass

from ..services.folder_service import FolderService
from ..services.settings_service import SettingsService
from ..telegram.readers import TelegramReader
from .activity import was_read_within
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
    def __init__(self, settings: SettingsService | None = None) -> None:
        self._settings = settings or SettingsService()
        self._manager: MountManager | None = None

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
        if not backend_available():
            raise MountNotAvailableError
        if self._manager is not None and self._manager.is_mounted:
            return self.status()
        loop = get_app_loop()
        if loop is None:
            raise MountLoopUnavailableError
        target = (drive or await self._settings.get_mount_drive()).strip()
        await self._settings.set_mount_drive(target)
        manager = MountManager(
            mountpoint=target,
            loop=loop,
            folders=FolderService(),
            reader=TelegramReader(),
        )
        # The backend's start() blocks while the host issues callbacks that
        # marshal back onto this loop; run it off-loop so the loop stays free.
        try:
            await asyncio.wait_for(asyncio.to_thread(manager.mount), timeout=_MOUNT_START_TIMEOUT)
        except TimeoutError as exc:
            # Bring-up hung: tear down so no volume is left orphaned.
            await asyncio.to_thread(manager.unmount)
            raise MountStartTimeoutError from exc
        self._manager = manager
        return self.status()

    async def unmount(self) -> MountStatus:
        if self._manager is not None:
            await asyncio.to_thread(self._manager.unmount)
        return self.status()

    def active(self) -> bool:
        """True while the drive is mounted and being actively read, so the GUI
        defers auto-lock (which unmounts) instead of cutting off a live read."""
        mounted = self._manager is not None and self._manager.is_mounted
        return mounted and was_read_within(_MOUNT_ACTIVE_WINDOW)

    def notices(self) -> list[str]:
        """Drain user-facing notices raised by mount callbacks (e.g. a copy was
        refused because the destination folder has no bound upload channel)."""
        return drain_notices()
