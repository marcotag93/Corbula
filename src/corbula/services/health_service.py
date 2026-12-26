"""Read-only environment diagnostics for the System Health panel.

Inspects optional host dependencies (``cryptg``, ``ffmpeg``/``ffprobe``,
allowlisted external players, WinFsp/FUSE mount driver), Telegram ``FloodGate``
backoff state, thumbnail cache usage, and local log/database footprint without
performing any network calls, writes, or mount operations.
"""

from __future__ import annotations

import asyncio
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import Settings, get_settings
from ..mount.backend import driver_hint
from ..mount.service import MountService
from ..telegram.client import is_cryptg_active
from ..telegram.readers import TelegramReader
from .external_player_service import (
    EXTERNAL_PLAYERS,
    PLAYER_LABELS,
    ExternalPlayerName,
    _find_on_path,
    available_players,
)
from .settings_service import SettingsService
from .thumbnail_cache import ThumbnailCache

_VERSION_TIMEOUT = 3.0
_FFMPEG_VERSION_RE = re.compile(r"^ffmpeg\s+version\s+(\S+)", re.IGNORECASE)


@dataclass(slots=True, frozen=True)
class FfmpegHealth:
    available: bool
    ffmpeg_available: bool
    ffprobe_available: bool
    version: str | None


@dataclass(slots=True, frozen=True)
class PlayersHealth:
    preferred: str
    available: dict[ExternalPlayerName, bool]
    detected: list[str]


@dataclass(slots=True, frozen=True)
class MountHealth:
    available: bool
    backend: str
    mounted: bool
    mountpoint: str | None
    default_mountpoint: str
    auto_mount: bool
    hint: str | None


@dataclass(slots=True, frozen=True)
class FloodGateHealth:
    active: bool
    wait_seconds: float


@dataclass(slots=True, frozen=True)
class ThumbnailCacheHealth:
    files: int
    bytes: int
    max_bytes: int


@dataclass(slots=True, frozen=True)
class LogHealth:
    path: str
    exists: bool
    bytes: int
    total_bytes: int
    files: int
    level: str


@dataclass(slots=True, frozen=True)
class DatabaseHealth:
    bytes: int


@dataclass(slots=True, frozen=True)
class SystemHealthView:
    version: str
    python_version: str
    platform: str
    cryptg_available: bool
    ffmpeg: FfmpegHealth
    players: PlayersHealth
    mount: MountHealth
    flood_gate: FloodGateHealth
    thumbnail_cache: ThumbnailCacheHealth
    logs: LogHealth
    database: DatabaseHealth


def _subprocess_kwargs() -> dict[str, Any]:
    if not sys.platform.startswith("win"):
        return {}
    kwargs: dict[str, Any] = {}
    no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if no_window:
        kwargs["creationflags"] = no_window
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    startf_use = int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0))
    if startupinfo_cls is not None and startf_use:
        info = startupinfo_cls()
        info.dwFlags |= startf_use
        info.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = info
    return kwargs


def _parse_ffmpeg_version(output: str) -> str | None:
    first = next((line.strip() for line in output.splitlines() if line.strip()), "")
    if not first:
        return None
    match = _FFMPEG_VERSION_RE.match(first)
    if match:
        return match.group(1)[:64]
    return first[:80]


def _probe_ffmpeg() -> FfmpegHealth:
    ffmpeg_exe = _find_on_path("ffmpeg")
    ffprobe_exe = _find_on_path("ffprobe")
    version: str | None = None
    if ffmpeg_exe:
        try:
            proc = subprocess.run(  # noqa: S603
                [ffmpeg_exe, "-version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_VERSION_TIMEOUT,
                check=False,
                **_subprocess_kwargs(),
            )
            if getattr(proc, "returncode", 0) == 0:
                version = _parse_ffmpeg_version(proc.stdout or proc.stderr or "")
        except (OSError, subprocess.SubprocessError):
            version = None
    has_ffmpeg = ffmpeg_exe is not None
    has_ffprobe = ffprobe_exe is not None
    return FfmpegHealth(
        available=has_ffmpeg and has_ffprobe,
        ffmpeg_available=has_ffmpeg,
        ffprobe_available=has_ffprobe,
        version=version,
    )


def _mount_backend_label(platform_name: str | None = None) -> str:
    plat = sys.platform if platform_name is None else platform_name
    if plat == "win32":
        return "WinFsp"
    if plat == "darwin":
        return "FUSE (macFUSE / FUSE-T)"
    return "FUSE (libfuse)"


def _log_stats(settings: Settings) -> LogHealth:
    primary = settings.data_dir / "app.log"
    exists = False
    primary_bytes = 0
    try:
        if primary.is_file():
            exists = True
            primary_bytes = primary.stat().st_size
    except OSError:
        exists = False
        primary_bytes = 0

    files = 0
    total_bytes = 0
    try:
        candidates = list(settings.data_dir.glob("app.log*"))
    except OSError:
        candidates = []
    for path in candidates:
        if path.name != "app.log" and not path.name.startswith("app.log."):
            continue
        try:
            if path.is_file():
                files += 1
                total_bytes += path.stat().st_size
        except OSError:
            continue
    return LogHealth(
        path=str(primary),
        exists=exists,
        bytes=primary_bytes,
        total_bytes=total_bytes,
        files=files,
        level=settings.log_level,
    )


def _database_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        try:
            if candidate.is_file():
                total += candidate.stat().st_size
        except OSError:
            continue
    return total


class HealthService:
    """Collects read-only host and runtime diagnostics."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        settings_service: SettingsService,
        mount: MountService,
        reader: TelegramReader,
        thumbs: ThumbnailCache,
    ) -> None:
        self._settings = settings
        self._settings_service = settings_service
        self._mount = mount
        self._reader = reader
        self._thumbs = thumbs

    def _collect_host_snapshot(
        self,
        settings: Settings,
    ) -> tuple[
        bool,
        FfmpegHealth,
        dict[ExternalPlayerName, bool],
        tuple[int, int],
        LogHealth,
        int,
    ]:
        cryptg_ok = is_cryptg_active()
        ffmpeg = _probe_ffmpeg()
        players = available_players()
        thumb_stats = self._thumbs.stats()
        logs = _log_stats(settings)
        db_bytes = _database_bytes(settings.db_path)
        return cryptg_ok, ffmpeg, players, thumb_stats, logs, db_bytes

    async def collect(self) -> SystemHealthView:
        settings = self._settings or get_settings()
        preferred = await self._settings_service.get_preferred_player()
        auto_mount = await self._settings_service.get_auto_mount()
        default_mountpoint = await self._mount.default_mountpoint()
        mount_status = self._mount.status()
        (
            cryptg_ok,
            ffmpeg,
            players,
            (thumb_files, thumb_bytes),
            logs,
            db_bytes,
        ) = await asyncio.to_thread(self._collect_host_snapshot, settings)

        wait_seconds = round(max(0.0, float(self._reader.flood_wait_remaining())), 1)
        detected = [PLAYER_LABELS[name] for name in EXTERNAL_PLAYERS if players.get(name)]
        return SystemHealthView(
            version=__version__,
            python_version=platform.python_version(),
            platform=sys.platform,
            cryptg_available=cryptg_ok,
            ffmpeg=ffmpeg,
            players=PlayersHealth(
                preferred=preferred,
                available=players,
                detected=detected,
            ),
            mount=MountHealth(
                available=mount_status.available,
                backend=_mount_backend_label(),
                mounted=mount_status.mounted,
                mountpoint=mount_status.mountpoint,
                default_mountpoint=default_mountpoint,
                auto_mount=auto_mount,
                hint=None if mount_status.available else driver_hint(),
            ),
            flood_gate=FloodGateHealth(
                active=wait_seconds > 0.0,
                wait_seconds=wait_seconds,
            ),
            thumbnail_cache=ThumbnailCacheHealth(
                files=thumb_files,
                bytes=thumb_bytes,
                max_bytes=self._thumbs.max_bytes,
            ),
            logs=logs,
            database=DatabaseHealth(bytes=db_bytes),
        )
