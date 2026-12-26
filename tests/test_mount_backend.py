"""Backend selection probe, per-OS name policies, mountpoint validation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from corbula.mount.backend import backend_available, driver_hint
from corbula.mount.tree import POSIX_NAMES, WINDOWS_NAMES
from corbula.services.settings_service import normalize_mountpoint


def test_backend_available_windows_uses_winfspy_probe() -> None:
    from corbula.mount.backend import winfspy_installed

    with patch("corbula.mount.backend.winfspy_installed", return_value=True):
        assert backend_available("win32") is True
    with patch("corbula.mount.backend.winfspy_installed", return_value=False):
        assert backend_available("win32") is False

    # winfspy raises RuntimeError at import time when the native WinFsp driver is absent.
    real_import = __import__

    def _missing_driver(name: str, *args: object, **kwargs: object) -> object:
        if name == "winfspy":
            raise RuntimeError("The WinFsp library path is not provided")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    with patch("builtins.__import__", side_effect=_missing_driver):
        assert winfspy_installed() is False


def test_backend_available_posix_uses_fuse_probe() -> None:
    for platform in ("linux", "darwin"):
        with patch("corbula.mount.backend.fuse_installed", return_value=True):
            assert backend_available(platform) is True
        with patch("corbula.mount.backend.fuse_installed", return_value=False):
            assert backend_available(platform) is False


def test_driver_hint_names_the_platform_driver() -> None:
    assert "WinFsp" in driver_hint("win32")
    assert "macFUSE" in driver_hint("darwin")
    assert "libfuse" in driver_hint("linux")


def test_windows_names_sanitize() -> None:
    assert WINDOWS_NAMES.sanitize('a<b>:"c', "fb") == "a_b___c"
    assert WINDOWS_NAMES.sanitize("name.", "fb") == "name"
    assert WINDOWS_NAMES.sanitize("CON.txt", "fb") == "fb"
    assert WINDOWS_NAMES.sanitize("", "fb") == "fb"


def test_posix_names_sanitize_only_strips_slash_and_nul() -> None:
    assert POSIX_NAMES.sanitize("a/b", "fb") == "a_b"
    assert POSIX_NAMES.sanitize("a\x00b", "fb") == "a_b"
    assert POSIX_NAMES.sanitize('a<b>:"c|?*', "fb") == 'a<b>:"c|?*'
    assert POSIX_NAMES.sanitize("CON.txt", "fb") == "CON.txt"
    assert POSIX_NAMES.sanitize("name.", "fb") == "name."
    assert POSIX_NAMES.sanitize("", "fb") == "fb"


def test_posix_names_split_keeps_backslash_literal() -> None:
    assert POSIX_NAMES.split("/Movies/clip.mp4") == ["Movies", "clip.mp4"]
    assert POSIX_NAMES.split("/Movies/back\\slash.bin") == ["Movies", "back\\slash.bin"]
    assert WINDOWS_NAMES.split("\\Movies/clip.mp4") == ["Movies", "clip.mp4"]


def test_posix_reserved_paths_refuse_trash_and_indexer_junk() -> None:
    assert POSIX_NAMES.is_reserved("/.Trash/file")
    assert POSIX_NAMES.is_reserved("/.Trash-1000/file")
    assert POSIX_NAMES.is_reserved("/.Trashes")
    assert POSIX_NAMES.is_reserved("/Movies/.DS_Store")
    assert POSIX_NAMES.is_reserved("/.Spotlight-V100")
    assert POSIX_NAMES.is_reserved("/.fseventsd")
    assert POSIX_NAMES.is_reserved("/Movies/._clip.mp4")
    assert not POSIX_NAMES.is_reserved("/Movies/clip.mp4")
    assert not POSIX_NAMES.is_reserved("/.config")  # plain dotfiles stay allowed


def test_windows_reserved_paths_unchanged() -> None:
    assert WINDOWS_NAMES.is_reserved("\\$Recycle.Bin")
    assert WINDOWS_NAMES.is_reserved("\\Movies\\desktop.ini")
    assert not WINDOWS_NAMES.is_reserved("\\Movies\\clip.mp4")


def test_normalize_mountpoint_windows() -> None:
    assert normalize_mountpoint(" t:\\ ", windows=True) == "T:"
    assert normalize_mountpoint("W:", windows=True) == "W:"
    for bad in ("", "TT:", "T", "/mnt/x"):
        with pytest.raises(ValueError, match="drive"):
            normalize_mountpoint(bad, windows=True)


def test_normalize_mountpoint_posix(tmp_path: Path) -> None:
    target = tmp_path / "CorbulaDrive"
    assert normalize_mountpoint(str(target), windows=False) == str(target.resolve(strict=False))
    expanded = normalize_mountpoint("~/CorbulaDrive", windows=False)
    assert expanded == str(Path("~/CorbulaDrive").expanduser().resolve(strict=False))
    # Avoid /tmp because macOS symlinks /tmp -> /private/tmp, so /tmp/.. resolves to /private.
    dotdot_root = f"{tmp_path.anchor}corbula-nonexistent-dir/.."
    for bad in ("", "relative/dir", str(Path(tmp_path.anchor)), dotdot_root):
        with pytest.raises(ValueError, match="mount folder"):
            normalize_mountpoint(bad, windows=False)


def test_parse_linux_mountinfo_distinguishes_corbula_and_foreign() -> None:
    from corbula.mount.manager import _parse_linux_mountinfo

    sample = "\n".join(
        [
            "36 29 0:31 / /home/u/Corbula\\040Drive rw,nosuid - fuse.corbula corbula rw",
            "37 29 8:1 / /mnt/external rw - ext4 /dev/sdb1 rw",
            "38 29 0:32 / /mnt/other rw - ext4 corbula rw",
        ]
    )
    assert _parse_linux_mountinfo(sample, "/home/u/Corbula Drive") == (True, True)
    assert _parse_linux_mountinfo(sample, "/mnt/external") == (True, False)
    assert _parse_linux_mountinfo(sample, "/mnt/other") == (True, False)
    assert _parse_linux_mountinfo(sample, "/mnt/unused") == (False, False)


def test_parse_darwin_mount_distinguishes_corbula_and_foreign() -> None:
    from corbula.mount.manager import _parse_darwin_mount

    sample = "\n".join(
        [
            "corbula@macfuse0 on /Users/u/CorbulaDrive (macfuse, nodev, nosuid)",
            "/dev/disk3s1 on /Volumes/Backup (apfs, local, journaled)",
        ]
    )
    assert _parse_darwin_mount(sample, "/Users/u/CorbulaDrive") == (True, True)
    assert _parse_darwin_mount(sample, "/Volumes/Backup") == (True, False)
    assert _parse_darwin_mount(sample, "/Users/u/Empty") == (False, False)


def test_fuse_backend_refuses_foreign_mount_and_recovers_stale_stub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno as errno_mod

    from corbula.mount import manager as manager_mod
    from corbula.mount.manager import FuseBackend

    foreign_dir = tmp_path / "foreign"
    foreign_dir.mkdir()
    backend = FuseBackend(str(foreign_dir), operations=object(), volume_label="Telegram")
    unmount_calls: list[int] = []
    monkeypatch.setattr(backend, "_inspect_mount", lambda: (True, False))
    monkeypatch.setattr(backend, "_run_unmount", lambda: unmount_calls.append(1))

    with pytest.raises(ValueError, match="another filesystem"):
        backend._prepare_mountpoint()
    assert unmount_calls == []

    # Dead ENOTCONN FUSE stub must be detected and unmounted before mkdir.
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    stub_backend = FuseBackend(str(stub_dir), operations=object(), volume_label="Telegram")
    state = {"stale": True}

    real_lstat = manager_mod.os.lstat

    def _fake_lstat(path: object, *args: object, **kwargs: object) -> object:
        if state["stale"] and str(path) == stub_backend._mountpoint:
            raise OSError(errno_mod.ENOTCONN, "Transport endpoint is not connected")
        return real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]

    def _clear_stub() -> None:
        state["stale"] = False
        unmount_calls.append(2)

    monkeypatch.setattr(manager_mod.os, "lstat", _fake_lstat)
    monkeypatch.setattr(manager_mod.os.path, "ismount", lambda _: False)
    monkeypatch.setattr(stub_backend, "_run_unmount", _clear_stub)

    stub_backend._prepare_mountpoint()
    assert unmount_calls == [2]


def test_fuse_backend_stop_aborts_inflight_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from corbula.mount import manager as manager_mod
    from corbula.mount.manager import FuseBackend

    mount_dir = tmp_path / "abort"
    mount_dir.mkdir()
    backend = FuseBackend(str(mount_dir), operations=object(), volume_label="Telegram")
    serve_started = threading.Event()
    serve_release = threading.Event()
    unmount_calls: list[int] = []

    def _fake_serve() -> None:
        serve_started.set()
        serve_release.wait(timeout=2.0)

    def _fake_unmount() -> None:
        unmount_calls.append(1)
        serve_release.set()

    monkeypatch.setattr(backend, "_prepare_mountpoint", lambda: None)
    monkeypatch.setattr(backend, "_serve", _fake_serve)
    monkeypatch.setattr(backend, "_run_unmount", _fake_unmount)
    monkeypatch.setattr(manager_mod.os.path, "ismount", lambda _: False)

    t = threading.Thread(target=backend.start)
    t.start()
    assert serve_started.wait(timeout=2.0)
    assert backend.is_alive is True

    backend.stop()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert backend.is_alive is False
    assert len(unmount_calls) >= 1
