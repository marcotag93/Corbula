"""Mount / unmount lifecycle for the bookmark-folder filesystem.

``MountManager`` wires the shared services (one Telethon client, one SQLite
session — both views stay in sync with the GUI) and drives a per-OS
:class:`~corbula.mount.backend.FilesystemBackend`. The Windows backend wraps
WinFsp's ``FileSystem`` host; ``winfspy`` (and the native driver) are imported
lazily, so importing this module never fails on a machine without them —
:meth:`MountManager.mount` raises a clear error instead.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..services.folder_service import FolderService
from ..services.storage_service import StorageService
from ..services.upload_service import UploadService
from ..telegram.readers import TelegramReader
from .bridge import AsyncBridge
from .fuse_operations import FuseOperations
from .operations import MountOperations
from .tree import MountTree

if TYPE_CHECKING:
    import asyncio

    from .backend import FilesystemBackend

logger = logging.getLogger(__name__)

# A non-empty prefix makes WinFsp register the volume on its network device, so
# Explorer treats it as a slow/network drive and stops eagerly thumbnailing.
# WinFsp strips the prefix before callbacks, so path resolution is unaffected.
_NETWORK_PREFIX = r"\Corbula\bookmarks"


def _load_filesystem() -> Any:
    try:
        from winfspy import FileSystem  # noqa: PLC0415 (lazy: optional native dep)
    except ImportError as exc:  # pragma: no cover - depends on host
        raise RuntimeError(
            "winfspy / WinFsp not available. Install the 'mount' extra and the "
            "WinFsp driver from https://winfsp.dev to use the filesystem mount."
        ) from exc
    return FileSystem


def _load_fuse() -> Any:
    try:
        from fuse import FUSE  # noqa: PLC0415 (lazy: optional native dep)
    except Exception as exc:  # pragma: no cover - depends on host
        raise RuntimeError(
            "fusepy / FUSE not available. Install the 'mount' extra and a FUSE "
            "driver (libfuse on Linux; macFUSE or FUSE-T on macOS) to use the "
            "filesystem mount."
        ) from exc
    return FUSE


class WinFspBackend:  # pragma: no cover - requires WinFsp at runtime
    """winfspy ``FileSystem`` host for a Windows drive-letter / directory mount."""

    def __init__(self, mountpoint: str, operations: Any, network_prefix: str) -> None:
        self._mountpoint = mountpoint
        self._operations = operations
        self._network_prefix = network_prefix
        self._fs: Any | None = None

    def start(self) -> None:
        filesystem_cls = _load_filesystem()
        mountpoint = Path(self._mountpoint)
        is_drive = mountpoint.parent == mountpoint
        self._fs = filesystem_cls(
            self._mountpoint,
            self._operations,
            sector_size=512,
            sectors_per_allocation_unit=1,
            volume_creation_time=0,
            volume_serial_number=0,
            file_info_timeout=1000,
            case_sensitive_search=False,
            case_preserved_names=True,
            unicode_on_disk=True,
            persistent_acls=True,
            post_cleanup_when_modified_only=True,
            um_file_context_is_user_context2=True,
            read_only_volume=False,
            reject_irp_prior_to_transact0=not is_drive,
            file_system_name="Corbula",
            prefix=self._network_prefix,
        )
        try:
            self._fs.start()
        except BaseException:
            # Tear down a half-started host so WinFsp keeps no orphaned volume.
            self._force_stop()
            raise

    def stop(self) -> None:
        fs, self._fs = self._fs, None
        if fs is not None:
            fs.stop()

    def _force_stop(self) -> None:
        fs, self._fs = self._fs, None
        if fs is None:
            return
        try:
            fs.stop()
        except Exception:
            logger.exception("Failed to stop half-started mount at %s", self._mountpoint)


class FuseBackend:  # pragma: no cover - requires a FUSE driver at runtime
    """fusepy host for a POSIX directory mount (Linux libfuse, macOS macFUSE/FUSE-T).

    ``FUSE(...)`` blocks for the life of the mount, so it runs on a dedicated
    daemon thread; ``start()`` waits (bounded) for the volume to appear and
    tears down on failure, mirroring the WinFsp bring-up guarantees. Unmount
    goes through ``fusermount -u`` / ``umount`` with a lazy/forced fallback so
    exit never leaves a live volume behind.
    """

    _START_WAIT = 10.0
    _START_POLL = 0.05
    _STOP_WAIT = 5.0

    def __init__(self, mountpoint: str, operations: Any, volume_label: str) -> None:
        self._mountpoint = str(Path(mountpoint).expanduser())
        self._operations = operations
        self._volume_label = volume_label
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None

    def start(self) -> None:
        self._prepare_mountpoint()
        self._error = None
        thread = threading.Thread(target=self._serve, name="corbula-fuse", daemon=True)
        thread.start()
        self._thread = thread
        deadline = time.monotonic() + self._START_WAIT
        while time.monotonic() < deadline:
            if self._error is not None or not thread.is_alive():
                self._thread = None
                error = self._error
                raise RuntimeError(f"FUSE mount failed: {error or 'exited during bring-up'}")
            if os.path.ismount(self._mountpoint):
                return
            time.sleep(self._START_POLL)
        self.stop()  # bounded bring-up: never leave a half-mounted volume
        raise RuntimeError(f"FUSE mount at {self._mountpoint} did not come up in time")

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        self._run_unmount()
        if thread is not None:
            thread.join(self._STOP_WAIT)
            if thread.is_alive():
                logger.error("FUSE serve thread did not exit after unmount")

    def _serve(self) -> None:
        try:
            fuse_cls = _load_fuse()
            fuse_cls(self._operations, self._mountpoint, foreground=True, **self._options())
        except BaseException as exc:
            self._error = exc

    def _options(self) -> dict[str, Any]:
        options: dict[str, Any] = {"fsname": "corbula", "default_permissions": True}
        if sys.platform == "darwin":
            # Suppress AppleDouble/xattr writes — the POSIX analogue of the
            options.update(volname=self._volume_label, noappledouble=True, noapplexattr=True)
        else:
            options.update(noatime=True)
        return options

    def _prepare_mountpoint(self) -> None:
        # ValueError: user-fixable input -> the mount router maps it to a 400.
        path = Path(self._mountpoint)
        if os.path.ismount(self._mountpoint):
            self._run_unmount()  # clear a stale mount left by a crash
            if os.path.ismount(self._mountpoint):
                raise ValueError(f"{path} is already a mountpoint")
        path.mkdir(parents=True, exist_ok=True)
        if any(path.iterdir()):
            raise ValueError(f"mount folder {path} must be empty")

    def _run_unmount(self) -> None:
        for command in self._unmount_commands():
            if not os.path.ismount(self._mountpoint):
                return
            try:
                subprocess.run(command, check=False, capture_output=True, timeout=10)
            except Exception:
                logger.debug("Unmount command %s failed", command, exc_info=True)

    def _unmount_commands(self) -> list[list[str]]:
        if sys.platform == "darwin":
            return [
                ["umount", self._mountpoint],
                ["umount", "-f", self._mountpoint],
                ["diskutil", "unmount", "force", self._mountpoint],
            ]
        return [
            ["fusermount", "-u", self._mountpoint],
            ["fusermount3", "-u", self._mountpoint],
            ["fusermount", "-uz", self._mountpoint],
            ["umount", "-l", self._mountpoint],
        ]


class MountManager:  # pragma: no cover - requires a native driver at runtime
    """Start and stop a mounted volume backed by the bookmark-folder tree."""

    def __init__(
        self,
        mountpoint: str,
        loop: asyncio.AbstractEventLoop,
        folders: FolderService | None = None,
        reader: TelegramReader | None = None,
        uploader: UploadService | None = None,
        volume_label: str = "Telegram",
        network_prefix: str = _NETWORK_PREFIX,
    ) -> None:
        self._mountpoint = mountpoint
        self._bridge = AsyncBridge(loop)
        self._reader = reader or TelegramReader()
        folder_service = folders or FolderService()
        self._tree = MountTree(folder_service, self._reader)
        # Share one FolderService so reads, links and uploads hit the same DB.
        self._storage = StorageService(folders=folder_service, reader=self._reader)
        self._uploader = uploader or UploadService(folders=folder_service, storage=self._storage)
        self._volume_label = volume_label
        self._network_prefix = network_prefix
        self._backend: FilesystemBackend | None = None

    @property
    def is_mounted(self) -> bool:
        return self._backend is not None

    @property
    def mountpoint(self) -> str:
        return self._mountpoint

    def _create_backend(self) -> FilesystemBackend:
        if sys.platform == "win32":
            operations: Any = MountOperations(
                tree=self._tree,
                reader=self._reader,
                bridge=self._bridge,
                uploader=self._uploader,
                storage=self._storage,
                volume_label=self._volume_label,
            )
            return WinFspBackend(self._mountpoint, operations, self._network_prefix)
        operations = FuseOperations(
            tree=self._tree,
            reader=self._reader,
            bridge=self._bridge,
            uploader=self._uploader,
            storage=self._storage,
            volume_label=self._volume_label,
        )
        return FuseBackend(self._mountpoint, operations, self._volume_label)

    def mount(self) -> None:
        if self._backend is not None:
            return
        backend = self._create_backend()
        backend.start()  # cleans up a half-started host itself on failure
        self._backend = backend
        logger.info("Mounted bookmark folders at %s", self._mountpoint)

    def unmount(self) -> None:
        backend, self._backend = self._backend, None
        if backend is None:
            return
        backend.stop()
        logger.info("Unmounted %s", self._mountpoint)
