"""Unit tests for the read-only System Health diagnostics service."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from corbula.config import Settings
from corbula.db.session import Database
from corbula.mount.service import MountStatus
from corbula.services import health_service
from corbula.services.health_service import (
    FfmpegHealth,
    HealthService,
    _mount_backend_label,
    _parse_ffmpeg_version,
    _probe_ffmpeg,
    _subprocess_kwargs,
)
from corbula.services.settings_service import SettingsService
from corbula.services.thumbnail_cache import ThumbnailCache


class _FakeMount:
    def __init__(
        self,
        *,
        available: bool = True,
        mounted: bool = False,
        mountpoint: str | None = None,
        default: str = "T:",
    ) -> None:
        self._status = MountStatus(available=available, mounted=mounted, mountpoint=mountpoint)
        self._default = default
        self.mount_calls = 0
        self.status_threads: list[int] = []

    def status(self) -> MountStatus:
        self.status_threads.append(threading.get_ident())
        return self._status

    async def default_mountpoint(self) -> str:
        return self._default

    async def mount(self, _drive: str | None = None) -> MountStatus:
        self.mount_calls += 1
        raise AssertionError("HealthService must never trigger a real mount")


class _FakeReader:
    def __init__(self, flood_remaining: float = 0.0) -> None:
        self._flood = flood_remaining

    def flood_wait_remaining(self) -> float:
        return self._flood


def test_parse_ffmpeg_version_and_backend_labels() -> None:
    assert _parse_ffmpeg_version("ffmpeg version 7.1.1 Copyright (c) 2000-2025") == "7.1.1"
    assert _parse_ffmpeg_version("custom build header\nsecond line") == "custom build header"
    assert _parse_ffmpeg_version("   \n  ") is None

    assert _mount_backend_label("win32") == "WinFsp"
    assert _mount_backend_label("darwin") == "FUSE (macFUSE / FUSE-T)"
    assert _mount_backend_label("linux") == "FUSE (libfuse)"


def test_probe_ffmpeg_success_partial_error_and_windows_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_kwargs: list[dict[str, object]] = []

    def _fake_run(cmd: list[str], **kw: object) -> SimpleNamespace:
        seen_kwargs.append(kw)
        assert cmd == ["/usr/bin/ffmpeg", "-version"]
        return SimpleNamespace(
            returncode=0,
            stdout="ffmpeg version 7.0.2-static\nbuilt with gcc\n",
            stderr="",
        )

    with (
        patch.object(
            health_service,
            "_find_on_path",
            side_effect=lambda name: f"/usr/bin/{name}",
        ),
        patch.object(health_service.subprocess, "run", side_effect=_fake_run),
        patch.object(health_service.sys, "platform", "linux"),
    ):
        res = _probe_ffmpeg()
    assert res == FfmpegHealth(
        available=True,
        ffmpeg_available=True,
        ffprobe_available=True,
        version="7.0.2-static",
    )
    assert "creationflags" not in seen_kwargs[0]
    assert seen_kwargs[0]["encoding"] == "utf-8"
    assert seen_kwargs[0]["errors"] == "replace"

    # Non-zero exit code never mistakes an error banner for an ffmpeg version.
    with (
        patch.object(
            health_service,
            "_find_on_path",
            side_effect=lambda name: f"/usr/bin/{name}",
        ),
        patch.object(
            health_service.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr="missing DLL"),
        ),
    ):
        bad_rc = _probe_ffmpeg()
    assert bad_rc == FfmpegHealth(
        available=True,
        ffmpeg_available=True,
        ffprobe_available=True,
        version=None,
    )

    # Partial: ffmpeg present without ffprobe, and subprocess timeout stays safe.
    with (
        patch.object(
            health_service,
            "_find_on_path",
            side_effect=lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None,
        ),
        patch.object(
            health_service.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["ffmpeg", "-version"], 3.0),
        ),
    ):
        partial = _probe_ffmpeg()
    assert partial == FfmpegHealth(
        available=False,
        ffmpeg_available=True,
        ffprobe_available=False,
        version=None,
    )

    # Windows subprocess kwargs hide console window without touching host OS.
    class _FakeStartupInfo:
        def __init__(self) -> None:
            self.dwFlags = 0
            self.wShowWindow = 99

    monkeypatch.setattr(health_service.sys, "platform", "win32")
    monkeypatch.setattr(health_service.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(health_service.subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
    monkeypatch.setattr(health_service.subprocess, "STARTF_USESHOWWINDOW", 1, raising=False)
    monkeypatch.setattr(health_service.subprocess, "SW_HIDE", 0, raising=False)
    win_kw = _subprocess_kwargs()
    assert win_kw["creationflags"] == 0x08000000
    assert win_kw["startupinfo"].dwFlags == 1
    assert win_kw["startupinfo"].wShowWindow == 0


def test_thumbnail_cache_stats_counts_jpg_only(tmp_path: Path) -> None:
    missing_cache = ThumbnailCache(tmp_path / "does_not_exist", max_bytes=1024)
    assert missing_cache.stats() == (0, 0)
    assert missing_cache.max_bytes == 1024

    cache = ThumbnailCache(tmp_path / "thumbs", max_bytes=4096)
    sub = tmp_path / "thumbs" / "100"
    sub.mkdir(parents=True)
    (sub / "1.jpg").write_bytes(b"a" * 100)
    (sub / "2.jpg").write_bytes(b"b" * 250)
    (sub / "2.jpg.tmp.deadbeef").write_bytes(b"c" * 999)
    assert cache.stats() == (2, 350)


@pytest.mark.asyncio
async def test_health_service_collect_aggregates_read_only_diagnostics(
    db: Database, tmp_path: Path
) -> None:
    settings = Settings(data_dir=tmp_path, log_level="DEBUG", thumbs_cache_max_bytes=10_000)
    settings.ensure_dirs()
    (settings.thumbs_dir / "42").mkdir(parents=True)
    (settings.thumbs_dir / "42" / "1.jpg").write_bytes(b"x" * 120)
    (settings.data_dir / "app.log").write_bytes(b"log" * 20)
    (settings.data_dir / "app.log.1").write_bytes(b"old" * 10)
    settings.db_path.write_bytes(b"d" * 500)
    Path(f"{settings.db_path}-wal").write_bytes(b"w" * 200)

    settings_service = SettingsService(db=db, settings=settings)
    await settings_service.set_preferred_player("mpv")
    await settings_service.set_auto_mount(True)

    mount = _FakeMount(available=True, mounted=True, mountpoint="Y:", default="Y:")
    reader = _FakeReader(flood_remaining=12.34)
    thumbs = ThumbnailCache(settings.thumbs_dir, settings.thumbs_cache_max_bytes)

    service = HealthService(
        settings=settings,
        settings_service=settings_service,
        mount=mount,  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
        thumbs=thumbs,
    )

    caller_thread = threading.get_ident()
    with (
        patch.object(health_service, "is_cryptg_active", return_value=True),
        patch.object(
            health_service,
            "_probe_ffmpeg",
            return_value=FfmpegHealth(True, True, True, "7.1"),
        ),
        patch.object(
            health_service,
            "available_players",
            return_value={"vlc": True, "frame": False, "mpv": True, "iina": False},
        ),
    ):
        view = await service.collect()

    assert mount.mount_calls == 0
    assert mount.status_threads == [caller_thread]
    assert view.cryptg_available is True
    assert view.ffmpeg.available is True
    assert view.ffmpeg.version == "7.1"
    assert view.players.preferred == "mpv"
    assert view.players.detected == ["VLC", "mpv"]
    assert view.mount.available is True
    assert view.mount.mounted is True
    assert view.mount.mountpoint == "Y:"
    assert view.mount.auto_mount is True
    assert view.mount.hint is None
    assert view.flood_gate.active is True
    assert view.flood_gate.wait_seconds == 12.3
    assert view.thumbnail_cache.files == 1
    assert view.thumbnail_cache.bytes == 120
    assert view.thumbnail_cache.max_bytes == 10_000
    assert view.logs.exists is True
    assert view.logs.bytes == 60
    assert view.logs.total_bytes == 90
    assert view.logs.files == 2
    assert view.logs.level == "DEBUG"
    assert view.database.bytes == 700

    # Missing mount driver includes install hint and clears flood gate when 0.
    missing_mount = _FakeMount(available=False, mounted=False, mountpoint=None, default="T:")
    service_missing = HealthService(
        settings=settings,
        settings_service=settings_service,
        mount=missing_mount,  # type: ignore[arg-type]
        reader=_FakeReader(0.0),  # type: ignore[arg-type]
        thumbs=thumbs,
    )
    with (
        patch.object(health_service, "is_cryptg_active", return_value=False),
        patch.object(
            health_service,
            "_probe_ffmpeg",
            return_value=FfmpegHealth(False, False, False, None),
        ),
        patch.object(
            health_service,
            "available_players",
            return_value={"vlc": False, "frame": False, "mpv": False, "iina": False},
        ),
    ):
        view2 = await service_missing.collect()

    assert view2.cryptg_available is False
    assert view2.mount.available is False
    assert view2.mount.hint
    assert view2.flood_gate.active is False
    assert view2.flood_gate.wait_seconds == 0.0
