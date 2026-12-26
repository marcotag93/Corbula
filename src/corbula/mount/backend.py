"""Per-OS filesystem backend selection.

Windows mounts through winfspy/WinFsp; Linux and macOS will mount through
fusepy (libfuse / macFUSE / FUSE-T) once the FUSE backend lands. The probes
here are import checks only — no driver is touched.
"""

from __future__ import annotations

import sys
from typing import Protocol


class FilesystemBackend(Protocol):
    """A blocking filesystem host: ``start()`` serves until ``stop()``."""

    @property
    def is_alive(self) -> bool: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...


def winfspy_installed() -> bool:
    try:
        # winfspy resolves the WinFsp DLL at import time and raises RuntimeError/OSError
        # when the native driver is not installed.
        import winfspy  # noqa: F401, PLC0415 (optional native dep, checked at runtime)
    except Exception:
        return False
    return True


def fuse_installed() -> bool:
    try:
        # fusepy loads libfuse / macFUSE / FUSE-T at import time and raises
        # EnvironmentError when no driver library is present.
        import fuse  # noqa: F401, PLC0415 (optional native dep, checked at runtime)
    except Exception:
        return False
    return True


def backend_available(platform: str = sys.platform) -> bool:
    if platform == "win32":
        return winfspy_installed()
    return fuse_installed()


def driver_hint(platform: str = sys.platform) -> str:
    """User-facing message for a missing mount driver on this platform."""
    if platform == "win32":
        return (
            "WinFsp is not installed. Install the WinFsp driver from "
            "https://winfsp.dev and the 'mount' extra."
        )
    if platform == "darwin":
        return (
            "No FUSE driver available. Install macFUSE (https://macfuse.github.io) "
            "or FUSE-T and the 'mount' extra."
        )
    return "No FUSE driver available. Install libfuse and the 'mount' extra."
