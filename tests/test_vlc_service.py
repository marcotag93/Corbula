"""External player service tests — discovery, allowlist, URL validation & launch."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from corbula.services import external_player_service, vlc_service
from corbula.services.external_player_service import (
    available_players,
    find_player,
    player_available,
)
from corbula.services.external_player_service import launch_player as _real_launch_player
from corbula.services.vlc_service import launch_vlc as _real_launch_vlc
from corbula.services.vlc_service import vlc_available


def test_vlc_available_when_on_path() -> None:
    with (
        patch(
            "corbula.services.external_player_service._find_on_path",
            return_value="/usr/bin/vlc",
        ),
        patch("corbula.services.external_player_service.sys") as mock_sys,
    ):
        mock_sys.platform = "linux"
        assert vlc_available() is True
        assert player_available("vlc") is True


def test_vlc_not_available_on_linux() -> None:
    with (
        patch("corbula.services.external_player_service.shutil.which", return_value=None),
        patch("corbula.services.external_player_service.sys") as mock_sys,
    ):
        mock_sys.platform = "linux"
        assert vlc_available() is False
        assert available_players() == {
            "vlc": False,
            "frame": False,
            "mpv": False,
            "iina": False,
        }


def test_vlc_found_in_macos_applications(tmp_path: Path) -> None:
    app = tmp_path / "VLC.app" / "Contents" / "MacOS" / "VLC"
    app.parent.mkdir(parents=True)
    app.touch()
    with (
        patch("corbula.services.external_player_service.shutil.which", return_value=None),
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch("corbula.services.external_player_service._VLC_MAC_PATHS", (app,)),
    ):
        mock_sys.platform = "darwin"
        assert vlc_available() is True


def test_vlc_mac_paths_ignored_on_linux(tmp_path: Path) -> None:
    fake = tmp_path / "VLC"
    fake.touch()
    with (
        patch("corbula.services.external_player_service.shutil.which", return_value=None),
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch("corbula.services.external_player_service._VLC_MAC_PATHS", (fake,)),
    ):
        mock_sys.platform = "linux"
        assert vlc_available() is False


def test_frame_player_discovery_windows_macos_and_linux_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data = tmp_path / "LocalAppData"
    frame_exe = local_app_data / "Programs" / "Frame" / "Frame.exe"
    frame_exe.parent.mkdir(parents=True)
    frame_exe.write_bytes(b"exe")

    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "ProgramFiles"))
    monkeypatch.setenv("PATH", "")

    with patch("corbula.services.external_player_service.sys") as mock_sys:
        mock_sys.platform = "win32"
        assert find_player("frame") == str(frame_exe)
        assert player_available("frame") is True

    # Hyphenated package directory layout on Windows.
    frame_exe.unlink()
    hyphen_exe = local_app_data / "frame-player" / "frame-player.exe"
    hyphen_exe.parent.mkdir(parents=True)
    hyphen_exe.write_bytes(b"exe")
    with patch("corbula.services.external_player_service.sys") as mock_sys:
        mock_sys.platform = "win32"
        assert find_player("frame") == str(hyphen_exe)

    # Frame Player is not supported on Linux even if PATH would match a binary.
    with (
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service._find_on_path",
            return_value="/usr/bin/frame-player",
        ),
    ):
        mock_sys.platform = "linux"
        assert find_player("frame") is None
        assert player_available("frame") is False

    # macOS bundle discovery.
    mac_bin = tmp_path / "Frame.app" / "Contents" / "MacOS" / "Frame"
    mac_bin.parent.mkdir(parents=True)
    mac_bin.write_bytes(b"bin")
    with (
        patch("corbula.services.external_player_service.shutil.which", return_value=None),
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch("corbula.services.external_player_service._FRAME_MAC_PATHS", (mac_bin,)),
    ):
        mock_sys.platform = "darwin"
        assert find_player("frame") == str(mac_bin)
        assert player_available("frame") is True


def test_mpv_and_iina_discovery_by_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data = tmp_path / "LocalAppData"
    mpv_win = local_app_data / "Programs" / "mpv" / "mpv.exe"
    mpv_win.parent.mkdir(parents=True)
    mpv_win.write_bytes(b"exe")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "ProgramFiles"))
    monkeypatch.setenv("PATH", "")

    with patch("corbula.services.external_player_service.sys") as mock_sys:
        mock_sys.platform = "win32"
        assert find_player("mpv") == str(mpv_win)
        assert player_available("mpv") is True
        # IINA is macOS-only.
        assert find_player("iina") is None
        assert player_available("iina") is False

    # Linux supports mpv on PATH and excludes IINA even if a binary exists.
    with (
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service._find_on_path",
            side_effect=lambda name: f"/usr/bin/{name}",
        ),
    ):
        mock_sys.platform = "linux"
        assert find_player("mpv") == "/usr/bin/mpv"
        assert find_player("iina") is None

    # macOS discovers both mpv and IINA (iina-cli).
    mpv_mac = tmp_path / "mpv.app" / "Contents" / "MacOS" / "mpv"
    mpv_mac.parent.mkdir(parents=True)
    mpv_mac.write_bytes(b"bin")
    iina_mac = tmp_path / "IINA.app" / "Contents" / "MacOS" / "iina-cli"
    iina_mac.parent.mkdir(parents=True)
    iina_mac.write_bytes(b"bin")
    with (
        patch("corbula.services.external_player_service.shutil.which", return_value=None),
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch("corbula.services.external_player_service._MPV_MAC_PATHS", (mpv_mac,)),
        patch("corbula.services.external_player_service._IINA_MAC_PATHS", (iina_mac,)),
    ):
        mock_sys.platform = "darwin"
        assert find_player("mpv") == str(mpv_mac)
        assert find_player("iina") == str(iina_mac)


def test_unknown_player_rejected_by_allowlist() -> None:
    assert find_player("mplayer") is None
    assert player_available("mplayer") is False
    assert player_available("builtin") is False
    with pytest.raises(ValueError, match="Unsupported external player"):
        _real_launch_player("mplayer", "http://127.0.0.1:8765/api/v1/media/1/2")
    with pytest.raises(ValueError, match="Unsupported external player"):
        _real_launch_player("/bin/sh", "http://127.0.0.1:8765/api/v1/media/1/2")


def test_launch_validates_loopback_url_and_builds_player_args() -> None:
    for bad_url in (
        "https://evil.example/api/v1/media/1/2",
        "file:///etc/passwd",
        "http://127.0.0.1:8765/api/v1/folders",
        "http://user@127.0.0.1:8765/api/v1/media/1/2",
        "http://127.0.0.1:8765/api/v1/media/../../folders",
        "http://127.0.0.1:99999/api/v1/media/1/2",
        "http://127.0.0.1:abc/api/v1/media/1/2",
        " http://127.0.0.1:8765/api/v1/media/1/2",
        "http://127.0.0.1:8765/api/v1/media/1/2\r\n",
    ):
        with pytest.raises(ValueError):
            _real_launch_vlc(bad_url)
        with pytest.raises(ValueError):
            _real_launch_player("frame", bad_url)
        with pytest.raises(ValueError):
            _real_launch_player("mpv", bad_url)
        with pytest.raises(ValueError):
            _real_launch_player("iina", bad_url)

    spawned: list[tuple[list[str], dict[str, object]]] = []
    with (
        patch(
            "corbula.services.external_player_service.find_player",
            return_value="/usr/bin/vlc",
        ),
        patch(
            "corbula.services.external_player_service.subprocess.Popen",
            side_effect=lambda cmd, **kw: spawned.append((cmd, kw)),
        ),
    ):
        _real_launch_vlc("http://127.0.0.1:8765/api/v1/media/1/2")
    assert spawned[0][0] == [
        "/usr/bin/vlc",
        "--no-video-title-show",
        "--",
        "http://127.0.0.1:8765/api/v1/media/1/2",
    ]
    assert "shell" not in spawned[0][1]

    spawned.clear()
    no_win = 0x08000000
    new_group = 0x00000200
    detached = 0x00000008
    with (
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service.find_player",
            return_value=r"C:\Program Files\Frame\FramePlayer.exe",
        ),
        patch(
            "corbula.services.external_player_service.subprocess.CREATE_NO_WINDOW",
            no_win,
            create=True,
        ),
        patch(
            "corbula.services.external_player_service.subprocess.CREATE_NEW_PROCESS_GROUP",
            new_group,
            create=True,
        ),
        patch(
            "corbula.services.external_player_service.subprocess.Popen",
            side_effect=lambda cmd, **kw: spawned.append((cmd, kw)),
        ),
    ):
        mock_sys.platform = "win32"
        _real_launch_player("frame", "http://127.0.0.1:8765/api/v1/media/1/2")
    assert spawned[0][0] == [
        r"C:\Program Files\Frame\FramePlayer.exe",
        "http://127.0.0.1:8765/api/v1/media/1/2",
    ]
    assert "shell" not in spawned[0][1]
    assert "startupinfo" not in spawned[0][1]
    assert spawned[0][1]["creationflags"] == (no_win | new_group)
    assert (int(spawned[0][1]["creationflags"]) & detached) == 0  # type: ignore[arg-type]

    spawned.clear()
    with (
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service.find_player",
            return_value="/usr/bin/vlc",
        ),
        patch(
            "corbula.services.external_player_service.subprocess.Popen",
            side_effect=lambda cmd, **kw: spawned.append((cmd, kw)),
        ),
    ):
        mock_sys.platform = "linux"
        _real_launch_vlc("http://127.0.0.1:8765/api/v1/media/1/2")
    assert spawned[0][1].get("start_new_session") is True
    assert "creationflags" not in spawned[0][1]

    # mpv uses '--' before the URL; iina-cli uses '--no-stdin' (because '--' starts
    # raw mpv options in iina-cli and DEVNULL stdin triggers stdin-stream errors).
    spawned.clear()
    with (
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service.find_player",
            side_effect=lambda p: (
                "/usr/bin/mpv" if p == "mpv" else "/Applications/IINA.app/Contents/MacOS/iina-cli"
            ),
        ),
        patch(
            "corbula.services.external_player_service.subprocess.Popen",
            side_effect=lambda cmd, **kw: spawned.append((cmd, kw)),
        ),
    ):
        mock_sys.platform = "darwin"
        _real_launch_player("mpv", "http://127.0.0.1:8765/api/v1/media/1/2")
        _real_launch_player("iina", "http://127.0.0.1:8765/api/v1/media/1/2")
    assert spawned[0][0] == ["/usr/bin/mpv", "--", "http://127.0.0.1:8765/api/v1/media/1/2"]
    assert spawned[1][0] == [
        "/Applications/IINA.app/Contents/MacOS/iina-cli",
        "--no-stdin",
        "http://127.0.0.1:8765/api/v1/media/1/2",
    ]


def test_launch_missing_binary_and_oserror_handling() -> None:
    with (
        patch("corbula.services.external_player_service.find_player", return_value=None),
        pytest.raises(FileNotFoundError, match="Frame Player not found"),
    ):
        _real_launch_player("frame", "http://127.0.0.1:8765/api/v1/media/1/2")

    with (
        patch("corbula.services.external_player_service.find_player", return_value="/bin/frame"),
        patch("corbula.services.external_player_service.sys") as mock_sys,
        patch(
            "corbula.services.external_player_service.subprocess.Popen",
            side_effect=OSError("exec failed"),
        ),
        pytest.raises(OSError, match="exec failed"),
    ):
        mock_sys.platform = "darwin"
        _real_launch_player("frame", "http://127.0.0.1:8765/api/v1/media/1/2")


def test_windows_path_lookup_ignores_cwd_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    rogue = cwd_dir / "vlc.exe"
    rogue.write_bytes(b"rogue")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real = bin_dir / "vlc.exe"
    real.write_bytes(b"real")

    monkeypatch.chdir(cwd_dir)
    monkeypatch.setattr(external_player_service.sys, "platform", "win32")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(external_player_service.shutil, "which", lambda *_a, **_kw: str(rogue))

    assert vlc_service._find_on_path("vlc") == str(real)

    monkeypatch.setenv("PATH", f'"{bin_dir}"')
    assert vlc_service._find_on_path("vlc") == str(real)

    monkeypatch.setenv("PATH", "")
    assert vlc_service._find_on_path("vlc") is None

    # Broken symlink / OSError in Path.resolve falls back safely to explicit PATH scan.
    monkeypatch.setenv("PATH", str(bin_dir))

    def _boom_resolve(_self: Path, strict: bool = False) -> Path:
        raise OSError("resolve failed")

    monkeypatch.setattr(Path, "resolve", _boom_resolve)
    assert vlc_service._find_on_path("vlc") == str(real)


def test_find_player_ignores_permission_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(_self: Path) -> bool:
        raise PermissionError("access denied")

    monkeypatch.setattr(external_player_service.sys, "platform", "win32")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(Path, "is_file", _deny)
    assert find_player("frame") is None
    assert find_player("vlc") is None
