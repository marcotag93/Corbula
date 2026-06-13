"""Backend selection probe, per-OS name policies, mountpoint validation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from corbula.mount.backend import backend_available, driver_hint
from corbula.mount.tree import POSIX_NAMES, WINDOWS_NAMES
from corbula.services.settings_service import normalize_mountpoint


def test_backend_available_windows_uses_winfspy_probe() -> None:
    with patch("corbula.mount.backend.winfspy_installed", return_value=True):
        assert backend_available("win32") is True
    with patch("corbula.mount.backend.winfspy_installed", return_value=False):
        assert backend_available("win32") is False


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
    assert normalize_mountpoint(str(target), windows=False) == str(target)
    expanded = normalize_mountpoint("~/CorbulaDrive", windows=False)
    assert expanded == str(Path("~/CorbulaDrive").expanduser())
    for bad in ("", "relative/dir", str(Path(tmp_path.anchor))):
        with pytest.raises(ValueError, match="mount folder"):
            normalize_mountpoint(bad, windows=False)
