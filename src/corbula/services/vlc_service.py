"""VLC media player launcher.

Locates the VLC executable on the host and launches it with a streaming URL.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_VLC_NAMES = ("vlc",)
_VLC_WIN_PATHS = (
    Path(r"C:\Program Files\VideoLAN\VLC\vlc.exe"),
    Path(r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"),
)
_VLC_MAC_PATHS = (
    Path("/Applications/VLC.app/Contents/MacOS/VLC"),
    Path("~/Applications/VLC.app/Contents/MacOS/VLC").expanduser(),
)


def _install_candidates() -> tuple[Path, ...]:
    if sys.platform.startswith("win"):
        return _VLC_WIN_PATHS
    if sys.platform == "darwin":
        return _VLC_MAC_PATHS
    return ()


def _find_vlc() -> str | None:
    for name in _VLC_NAMES:
        path = shutil.which(name)
        if path:
            return path
    for candidate in _install_candidates():
        if candidate.exists():
            return str(candidate)
    return None


def vlc_available() -> bool:
    return _find_vlc() is not None


def launch_vlc(url: str) -> None:
    vlc = _find_vlc()
    if vlc is None:
        raise FileNotFoundError("VLC not found")
    try:
        kwargs: dict[str, Any] = {}
        if sys.platform.startswith("win"):
            kwargs["creationflags"] = (
                subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(  # noqa: S603
            [vlc, "--no-video-title-show", url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError:
        logger.exception("Failed to launch VLC")
        raise
