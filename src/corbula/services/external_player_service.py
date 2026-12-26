"""Allowlist-driven external media player discovery and launcher.

Locates supported external players (VLC, Frame Player, mpv, IINA) on the host
and launches them detached with a validated loopback ``/api/v1/media/``
streaming URL.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from ..config import LOOPBACK_HOSTS

logger = logging.getLogger(__name__)

ExternalPlayerName = Literal["vlc", "frame", "mpv", "iina"]
EXTERNAL_PLAYERS: tuple[ExternalPlayerName, ...] = ("vlc", "frame", "mpv", "iina")
PLAYER_LABELS: dict[ExternalPlayerName, str] = {
    "vlc": "VLC",
    "frame": "Frame Player",
    "mpv": "mpv",
    "iina": "IINA",
}

_VLC_WIN_PATHS = (
    Path(r"C:\Program Files\VideoLAN\VLC\vlc.exe"),
    Path(r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"),
)
_VLC_MAC_PATHS = (
    Path("/Applications/VLC.app/Contents/MacOS/VLC"),
    Path("~/Applications/VLC.app/Contents/MacOS/VLC").expanduser(),
)

_FRAME_WIN_DIRS = ("Frame", "FramePlayer", "Frame Player", "frame-player")
_FRAME_WIN_EXES = ("FramePlayer.exe", "Frame.exe", "Frame Player.exe", "frame-player.exe")
_FRAME_MAC_CANDIDATES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Frame.app", ("Frame", "frame-player", "frame")),
    ("FramePlayer.app", ("FramePlayer", "frame-player", "Frame")),
    ("Frame Player.app", ("Frame Player", "FramePlayer", "frame-player", "Frame")),
)
_FRAME_MAC_PATHS: tuple[Path, ...] = tuple(
    root / bundle / "Contents" / "MacOS" / exe
    for root in (Path("/Applications"), Path("~/Applications").expanduser())
    for bundle, exes in _FRAME_MAC_CANDIDATES
    for exe in exes
)
_MPV_MAC_PATHS = (
    Path("/Applications/mpv.app/Contents/MacOS/mpv"),
    Path("~/Applications/mpv.app/Contents/MacOS/mpv").expanduser(),
    Path("/opt/homebrew/bin/mpv"),
    Path("/usr/local/bin/mpv"),
)
_IINA_MAC_PATHS = (
    Path("/Applications/IINA.app/Contents/MacOS/iina-cli"),
    Path("~/Applications/IINA.app/Contents/MacOS/iina-cli").expanduser(),
    Path("/opt/homebrew/bin/iina-cli"),
    Path("/opt/homebrew/bin/iina"),
    Path("/usr/local/bin/iina-cli"),
    Path("/usr/local/bin/iina"),
)


@dataclass(slots=True, frozen=True)
class _PlayerSpec:
    label: str
    path_names: tuple[str, ...]
    extra_args: tuple[str, ...]
    win_supported: bool
    mac_supported: bool
    linux_supported: bool
    win_paths: Callable[[], tuple[Path, ...]]
    mac_paths: Callable[[], tuple[Path, ...]]


def _no_paths() -> tuple[Path, ...]:
    return ()


def _vlc_win_paths() -> tuple[Path, ...]:
    return _VLC_WIN_PATHS


def _vlc_mac_paths() -> tuple[Path, ...]:
    return _VLC_MAC_PATHS


def _win_install_roots() -> list[Path]:
    roots: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        local_root = Path(local_app_data)
        roots.append(local_root / "Programs")
        roots.append(local_root)
    program_files = os.environ.get("PROGRAMFILES", r"C:\Program Files").strip()
    if program_files:
        roots.append(Path(program_files))
    return roots


def _frame_win_paths() -> tuple[Path, ...]:
    return tuple(
        root / dirname / exe
        for root in _win_install_roots()
        for dirname in _FRAME_WIN_DIRS
        for exe in _FRAME_WIN_EXES
    )


def _frame_mac_paths() -> tuple[Path, ...]:
    return _FRAME_MAC_PATHS


def _mpv_win_paths() -> tuple[Path, ...]:
    return tuple(root / "mpv" / "mpv.exe" for root in _win_install_roots())


def _mpv_mac_paths() -> tuple[Path, ...]:
    return _MPV_MAC_PATHS


def _iina_mac_paths() -> tuple[Path, ...]:
    return _IINA_MAC_PATHS


_PLAYER_SPECS: dict[str, _PlayerSpec] = {
    "vlc": _PlayerSpec(
        label="VLC",
        path_names=("vlc",),
        extra_args=("--no-video-title-show", "--"),
        win_supported=True,
        mac_supported=True,
        linux_supported=True,
        win_paths=_vlc_win_paths,
        mac_paths=_vlc_mac_paths,
    ),
    "frame": _PlayerSpec(
        label="Frame Player",
        path_names=("frame-player", "frameplayer", "FramePlayer"),
        extra_args=(),
        win_supported=True,
        mac_supported=True,
        linux_supported=False,
        win_paths=_frame_win_paths,
        mac_paths=_frame_mac_paths,
    ),
    "mpv": _PlayerSpec(
        label="mpv",
        path_names=("mpv",),
        extra_args=("--",),
        win_supported=True,
        mac_supported=True,
        linux_supported=True,
        win_paths=_mpv_win_paths,
        mac_paths=_mpv_mac_paths,
    ),
    "iina": _PlayerSpec(
        label="IINA",
        path_names=("iina-cli", "iina"),
        # iina-cli treats '--' as the start of raw mpv options (not files), and
        # needs '--no-stdin' when spawned with stdin=DEVNULL.
        extra_args=("--no-stdin",),
        win_supported=False,
        mac_supported=True,
        linux_supported=False,
        win_paths=_no_paths,
        mac_paths=_iina_mac_paths,
    ),
}


def _is_file_safe(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _is_allowed_windows_hit(found: str, explicit_dirs: list[str]) -> bool:
    try:
        resolved_dir = Path(found).resolve().parent
        cwd = Path.cwd().resolve()
    except OSError:
        return False
    if resolved_dir != cwd:
        return True
    for entry in explicit_dirs:
        entry_path = Path(entry)
        if not entry_path.is_absolute():
            continue
        try:
            if resolved_dir == entry_path.resolve():
                return True
        except OSError:
            continue
    return False


def _find_on_path(name: str) -> str | None:
    env_path = os.environ.get("PATH", "")
    if not sys.platform.startswith("win"):
        return shutil.which(name, path=env_path)
    # On Windows shutil.which always checks CWD first even with path=; reject
    # CWD hits unless that directory is explicitly listed in PATH.
    explicit_dirs = [
        cleaned
        for entry in env_path.split(os.pathsep)
        if (cleaned := entry.strip().strip('"')) and cleaned != "."
    ]
    if not explicit_dirs:
        return None
    found = shutil.which(name, path=os.pathsep.join(explicit_dirs))
    if not found:
        return None
    if _is_allowed_windows_hit(found, explicit_dirs):
        return found
    for entry in explicit_dirs:
        dir_path = Path(entry)
        if not dir_path.is_absolute():
            continue
        for ext in (".exe", ".cmd", ".bat", ""):
            candidate = dir_path / f"{name}{ext}"
            if _is_file_safe(candidate):
                return str(candidate)
    return None


def _install_candidates(spec: _PlayerSpec) -> tuple[Path, ...]:
    if sys.platform.startswith("win"):
        return spec.win_paths()
    if sys.platform == "darwin":
        return spec.mac_paths()
    return ()


def _platform_supported(spec: _PlayerSpec) -> bool:
    if sys.platform.startswith("win"):
        return spec.win_supported
    if sys.platform == "darwin":
        return spec.mac_supported
    return spec.linux_supported


def find_player(player: str) -> str | None:
    """Locate an allowlisted external player binary on the host."""
    spec = _PLAYER_SPECS.get(player)
    if spec is None or not _platform_supported(spec):
        return None
    for name in spec.path_names:
        path = _find_on_path(name)
        if path:
            return path
    for candidate in _install_candidates(spec):
        if _is_file_safe(candidate):
            return str(candidate)
    return None


def player_available(player: str) -> bool:
    return find_player(player) is not None


def available_players() -> dict[ExternalPlayerName, bool]:
    return {name: player_available(name) for name in EXTERNAL_PLAYERS}


def _validate_stream_url(url: str) -> str:
    if not url.startswith("http://") or any(ch in url for ch in ("\r", "\n", "\x00")):
        raise ValueError("External player stream URL must be a local loopback HTTP URL")
    parsed = urlparse(url)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in LOOPBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("External player stream URL must be a local loopback HTTP URL")
    _ = parsed.port  # raises ValueError on malformed or out-of-range ports
    if not parsed.path.startswith("/api/v1/media/") or ".." in parsed.path.split("/"):
        raise ValueError("External player stream URL must target /api/v1/media/")
    return url


def _launch_player(player: str, url: str) -> None:
    spec = _PLAYER_SPECS.get(player)
    if spec is None:
        raise ValueError(f"Unsupported external player: {player!r}")
    validated_url = _validate_stream_url(url)
    exe = find_player(player)
    if exe is None:
        raise FileNotFoundError(f"{spec.label} not found")
    try:
        kwargs: dict[str, Any] = {}
        if sys.platform.startswith("win"):
            flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) | int(
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )
            if flags:
                kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        subprocess.Popen(  # noqa: S603
            [exe, *spec.extra_args, validated_url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError:
        logger.exception("Failed to launch %s", spec.label)
        raise


def launch_player(player: str, url: str) -> None:
    """Launch an allowlisted external player with a validated local stream URL."""
    _launch_player(player, url)


def vlc_available() -> bool:
    return player_available("vlc")


def launch_vlc(url: str) -> None:
    _launch_player("vlc", url)
