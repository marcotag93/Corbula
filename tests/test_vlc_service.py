"""VLC service tests — availability check and launch argument construction."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from corbula.services.vlc_service import vlc_available


def test_vlc_available_when_on_path() -> None:
    with patch("corbula.services.vlc_service.shutil.which", return_value="/usr/bin/vlc"):
        assert vlc_available() is True


def test_vlc_not_available() -> None:
    with (
        patch("corbula.services.vlc_service.shutil.which", return_value=None),
        patch("corbula.services.vlc_service.sys") as mock_sys,
    ):
        mock_sys.platform = "linux"
        assert vlc_available() is False


def test_vlc_found_in_macos_applications(tmp_path: Path) -> None:
    app = tmp_path / "VLC.app" / "Contents" / "MacOS" / "VLC"
    app.parent.mkdir(parents=True)
    app.touch()
    with (
        patch("corbula.services.vlc_service.shutil.which", return_value=None),
        patch("corbula.services.vlc_service.sys") as mock_sys,
        patch("corbula.services.vlc_service._VLC_MAC_PATHS", (app,)),
    ):
        mock_sys.platform = "darwin"
        assert vlc_available() is True


def test_vlc_mac_paths_ignored_on_linux(tmp_path: Path) -> None:
    fake = tmp_path / "VLC"
    fake.touch()
    with (
        patch("corbula.services.vlc_service.shutil.which", return_value=None),
        patch("corbula.services.vlc_service.sys") as mock_sys,
        patch("corbula.services.vlc_service._VLC_MAC_PATHS", (fake,)),
    ):
        mock_sys.platform = "linux"
        assert vlc_available() is False
