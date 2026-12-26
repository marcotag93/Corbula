"""Unit tests for GitHub Release update checks, SHA-256 verification, and handoff."""

from __future__ import annotations

import asyncio
import hashlib
import io
import threading
import urllib.error
from pathlib import Path
from typing import Any, ClassVar

import pytest

from corbula import config as cfg
from corbula.services import update_service as upd


def _settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True
) -> cfg.Settings:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_UPDATE_CHECK_ENABLED", "true" if enabled else "false")
    cfg.get_settings.cache_clear()
    return cfg.get_settings()


def _release_payload(
    *,
    tag: str = "v1.2.0",
    setup_digest: str | None = None,
    include_sums: bool = True,
    draft: bool = False,
    prerelease: bool = False,
) -> dict[str, Any]:
    ver = tag.lstrip("v")
    assets: list[dict[str, Any]] = [
        {
            "name": f"Corbula-{ver}-windows-x64-setup.exe",
            "browser_download_url": (
                f"https://github.com/marcotag93/Corbula/releases/download/{tag}/"
                f"Corbula-{ver}-windows-x64-setup.exe"
            ),
            "size": 1024,
            **({"digest": f"sha256:{setup_digest}"} if setup_digest else {}),
        },
        {
            "name": f"Corbula-{ver}-windows-x64-portable.exe",
            "browser_download_url": (
                f"https://github.com/marcotag93/Corbula/releases/download/{tag}/"
                f"Corbula-{ver}-windows-x64-portable.exe"
            ),
            "size": 2048,
        },
        {
            "name": f"Corbula-{ver}-macos-arm64.dmg",
            "browser_download_url": (
                f"https://github.com/marcotag93/Corbula/releases/download/{tag}/"
                f"Corbula-{ver}-macos-arm64.dmg"
            ),
            "size": 3072,
        },
        {
            "name": f"Corbula_{ver}_amd64.deb",
            "browser_download_url": (
                f"https://github.com/marcotag93/Corbula/releases/download/{tag}/"
                f"Corbula_{ver}_amd64.deb"
            ),
            "size": 4096,
        },
    ]
    if include_sums:
        assets.append(
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": (
                    f"https://github.com/marcotag93/Corbula/releases/download/{tag}/SHA256SUMS.txt"
                ),
                "size": 256,
            }
        )
    return {
        "tag_name": tag,
        "html_url": f"https://github.com/marcotag93/Corbula/releases/tag/{tag}",
        "body": "Bug fixes and improvements.",
        "published_at": "2026-12-26T10:00:00Z",
        "draft": draft,
        "prerelease": prerelease,
        "assets": assets,
    }


def test_parse_version_and_comparison() -> None:
    assert upd.parse_version("v1.2.3") == (1, 2, 3)
    assert upd.parse_version("1.10.0") == (1, 10, 0)
    assert upd.parse_version("v1.2.0-rc1") is None
    assert upd.parse_version("bad") is None
    assert upd.is_newer_version("v1.10.0", "1.2.0") is True
    assert upd.is_newer_version("1.0.0", "1.0.0") is False
    assert upd.is_newer_version("0.9.9", "1.0.0") is False


def test_url_and_checksum_validation() -> None:
    good = "https://github.com/marcotag93/Corbula/releases/tag/v1.2.0"
    assert upd.validate_release_url(good) == good
    assert upd.validate_release_url(upd.GITHUB_RELEASES_PAGE_URL) == upd.GITHUB_RELEASES_PAGE_URL
    for bad_rel in (
        "https://evil.example/marcotag93/Corbula/releases",
        "http://github.com/marcotag93/Corbula/releases/tag/v1.2.0",
        "javascript:alert(1)",
        "https://github.com/marcotag93/Corbula/releases/../../../evil/repo",
        "https://github.com/marcotag93/Corbula/releases-evil/tag/v1.2.0",
        "https://evil@github.com/marcotag93/Corbula/releases/tag/v1.2.0",
        "https://github.com:8443/marcotag93/Corbula/releases/tag/v1.2.0",
    ):
        assert upd.validate_release_url(bad_rel) == upd.GITHUB_RELEASES_PAGE_URL

    assert (
        upd.validate_download_url("https://objects.githubusercontent.com/corbula/a.exe")
        == "https://objects.githubusercontent.com/corbula/a.exe"
    )
    for bad_dl in (
        "http://github.com/marcotag93/Corbula/releases/download/v1/a.exe",
        "https://evil.example/a.exe",
        "https://user:pass@github.com/marcotag93/Corbula/releases/download/v1/a.exe",
        "https://github.com:8443/marcotag93/Corbula/releases/download/v1/a.exe",
    ):
        with pytest.raises(upd.UpdateIntegrityError):
            upd.validate_download_url(bad_dl)

    # Redirect handler must enforce HTTPS + host allowlist on every redirect hop.
    handler = upd._SafeHttpsRedirectHandler()
    orig_req = upd.urllib.request.Request(
        "https://github.com/marcotag93/Corbula/releases/download/v1.2.0/a.exe"
    )
    ok_redir = handler.redirect_request(
        orig_req,
        io.BytesIO(b""),
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/github-production-release-asset/a.exe",
    )
    assert ok_redir is not None
    assert ok_redir.full_url.startswith("https://objects.githubusercontent.com/")
    for bad_hop in (
        "http://objects.githubusercontent.com/a.exe",
        "https://evil.example/a.exe",
    ):
        with pytest.raises(upd.UpdateIntegrityError):
            handler.redirect_request(orig_req, io.BytesIO(b""), 302, "Found", {}, bad_hop)

    digest = "a" * 64
    assert upd.parse_sha256_digest(f"sha256:{digest.upper()}") == digest
    assert upd.parse_sha256_digest("not-a-hash") is None
    parsed = upd.parse_sha256sums(
        f"# comment\n{digest}  Corbula-1.2.0-windows-x64-setup.exe\n"
        f"{'b' * 64} *Corbula_1.2.0_amd64.deb\n"
        f"{'c' * 64}  ../evil.exe\n"
        f"{'d' * 64}  ..\n"
        f"{'e' * 64}  .hidden.exe\n"
    )
    assert parsed == {
        "Corbula-1.2.0-windows-x64-setup.exe": digest,
        "Corbula_1.2.0_amd64.deb": "b" * 64,
    }


def test_detect_install_info_covers_all_distributions(tmp_path: Path) -> None:
    # Source checkout
    src = upd.detect_install_info(frozen=False, executable=tmp_path / "python.exe")
    assert src.kind is upd.InstallKind.SOURCE
    assert src.can_auto_update is False

    # Windows Setup (onedir + unins000.exe)
    setup_dir = tmp_path / "setup"
    internal = setup_dir / "_internal"
    internal.mkdir(parents=True)
    (setup_dir / "unins000.exe").write_bytes(b"mz")
    win_setup = upd.detect_install_info(
        platform="win32",
        frozen=True,
        executable=setup_dir / "Corbula.exe",
        meipass=internal,
    )
    assert win_setup.kind is upd.InstallKind.WINDOWS_SETUP
    assert win_setup.can_auto_update is True
    assert win_setup.install_dir == setup_dir.resolve()

    # Windows Portable (onefile: _MEIPASS in temp dir)
    port_dir = tmp_path / "portable"
    port_dir.mkdir()
    temp_mei = tmp_path / "temp_mei"
    temp_mei.mkdir()
    win_port = upd.detect_install_info(
        platform="win32",
        frozen=True,
        executable=port_dir / "Corbula-1.0.0-windows-x64-portable.exe",
        meipass=temp_mei,
    )
    assert win_port.kind is upd.InstallKind.WINDOWS_PORTABLE
    assert win_port.can_auto_update is False

    # macOS .app writable vs read-only vs translocated
    mac_app = tmp_path / "Applications" / "Corbula.app"
    mac_exe = mac_app / "Contents" / "MacOS" / "corbula"
    mac_exe.parent.mkdir(parents=True)
    mac_ok = upd.detect_install_info(
        platform="darwin",
        frozen=True,
        executable=mac_exe,
        is_writable=lambda _p: True,
    )
    assert mac_ok.kind is upd.InstallKind.MACOS_APP
    assert mac_ok.can_auto_update is True
    mac_ro = upd.detect_install_info(
        platform="darwin",
        frozen=True,
        executable=mac_exe,
        is_writable=lambda _p: False,
    )
    assert mac_ro.kind is upd.InstallKind.MACOS_APP
    assert mac_ro.can_auto_update is False

    # Linux AppImage vs .deb
    appimg = upd.detect_install_info(
        platform="linux",
        frozen=True,
        executable=tmp_path / "corbula",
        env={"APPIMAGE": "/home/user/Corbula.AppImage"},
    )
    assert appimg.kind is upd.InstallKind.LINUX_APPIMAGE
    assert appimg.can_auto_update is False

    deb_ok = upd.detect_install_info(
        platform="linux",
        frozen=True,
        executable=Path("/opt/corbula/corbula"),
        env={},
        which=lambda cmd: f"/usr/bin/{cmd}",
    )
    assert deb_ok.kind is upd.InstallKind.LINUX_DEB
    assert deb_ok.can_auto_update is True

    deb_no_pkexec = upd.detect_install_info(
        platform="linux",
        frozen=True,
        executable=Path("/opt/corbula/corbula"),
        env={},
        which=lambda _cmd: None,
    )
    assert deb_no_pkexec.kind is upd.InstallKind.LINUX_DEB
    assert deb_no_pkexec.can_auto_update is False

    # Architecture mismatches must disable auto-update (prebuilt macOS=arm64, Linux=amd64, Win=x64).
    mac_intel = upd.detect_install_info(
        platform="darwin",
        machine="x86_64",
        frozen=True,
        executable=mac_exe,
        is_writable=lambda _p: True,
    )
    assert mac_intel.kind is upd.InstallKind.MACOS_APP
    assert mac_intel.can_auto_update is False

    mac_arm = upd.detect_install_info(
        platform="darwin",
        machine="arm64",
        frozen=True,
        executable=mac_exe,
        is_writable=lambda _p: True,
    )
    assert mac_arm.can_auto_update is True

    deb_arm = upd.detect_install_info(
        platform="linux",
        machine="aarch64",
        frozen=True,
        executable=Path("/opt/corbula/corbula"),
        env={},
        which=lambda cmd: f"/usr/bin/{cmd}",
    )
    assert deb_arm.kind is upd.InstallKind.LINUX_DEB
    assert deb_arm.can_auto_update is False

    win_32 = upd.detect_install_info(
        platform="win32",
        machine="x86",
        frozen=True,
        executable=setup_dir / "Corbula.exe",
        meipass=internal,
    )
    assert win_32.kind is upd.InstallKind.WINDOWS_SETUP
    assert win_32.can_auto_update is False


def test_build_handoff_command_for_supported_platforms(tmp_path: Path) -> None:
    installer = tmp_path / "Corbula-1.2.0-windows-x64-setup.exe"
    user_dir = tmp_path / "LocalAppData" / "Programs" / "Corbula"
    pid_file = tmp_path / "corbula.pid"
    cmd_user = upd.build_handoff_command(
        upd.PendingUpdate(
            kind=upd.InstallKind.WINDOWS_SETUP,
            version="1.2.0",
            installer_path=installer,
            install_dir=user_dir,
            executable=user_dir / "Corbula.exe",
            pid_file=pid_file,
        ),
        current_pid=4242,
        env={"LOCALAPPDATA": str(tmp_path / "LocalAppData")},
    )
    assert "/SILENT" in cmd_user
    assert "/NOCLOSEAPPLICATIONS" in cmd_user
    assert "/CLOSEAPPLICATIONS" not in cmd_user
    assert "/CURRENTUSER" in cmd_user
    assert "/CORBULA_WAIT_PID=4242" in cmd_user
    assert "/CORBULA_RELAUNCH=1" in cmd_user
    assert f"/CORBULA_PID_FILE={pid_file}" in cmd_user
    assert f"/DIR={user_dir}" in cmd_user

    sys_dir = tmp_path / "ProgramFiles" / "Corbula"
    cmd_sys = upd.build_handoff_command(
        upd.PendingUpdate(
            kind=upd.InstallKind.WINDOWS_SETUP,
            version="1.2.0",
            installer_path=installer,
            install_dir=sys_dir,
            executable=sys_dir / "Corbula.exe",
        ),
        current_pid=4242,
        env={"LOCALAPPDATA": str(tmp_path / "Other")},
    )
    assert "/ALLUSERS" in cmd_sys

    mac_cmd = upd.build_handoff_command(
        upd.PendingUpdate(
            kind=upd.InstallKind.MACOS_APP,
            version="1.2.0",
            installer_path=tmp_path / "Corbula-1.2.0-macos-arm64.dmg",
            install_dir=Path("/Applications/Corbula.app"),
            executable=None,
        ),
        current_pid=99,
    )
    assert mac_cmd[:2] == ["/bin/sh", "-c"]
    assert 'if kill -0 "$pid" 2>/dev/null; then exit 1; fi;' in mac_cmd[2]
    assert 'elif [ -d "$mnt/Contents" ];' in mac_cmd[2]
    assert "-force" in mac_cmd[2]
    assert mac_cmd[4:] == [
        "99",
        str(tmp_path / "Corbula-1.2.0-macos-arm64.dmg"),
        str(Path("/Applications/Corbula.app")),
    ]

    deb_cmd = upd.build_handoff_command(
        upd.PendingUpdate(
            kind=upd.InstallKind.LINUX_DEB,
            version="1.2.0",
            installer_path=tmp_path / "Corbula_1.2.0_amd64.deb",
            install_dir=Path("/opt/corbula"),
            executable=Path("/usr/bin/corbula"),
        ),
        current_pid=101,
    )
    assert deb_cmd[:2] == ["/bin/sh", "-c"]
    assert 'if kill -0 "$pid" 2>/dev/null; then exit 1; fi;' in deb_cmd[2]
    assert "--allow-downgrades" not in deb_cmd[2]
    assert "--force-confold" in deb_cmd[2]
    assert deb_cmd[4] == "101"

    with pytest.raises(upd.UpdateError):
        upd.build_handoff_command(
            upd.PendingUpdate(
                kind=upd.InstallKind.WINDOWS_PORTABLE,
                version="1.2.0",
                installer_path=installer,
                install_dir=None,
                executable=None,
            ),
            current_pid=1,
        )


async def test_check_caches_result_and_handles_portable_vs_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    calls = 0

    def _fetch() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _release_payload(tag="v1.2.0", setup_digest="a" * 64)

    portable_svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_PORTABLE,
            can_auto_update=False,
            reason="Portable build — download the new release from GitHub.",
        ),
        fetch_release=_fetch,
    )
    st1 = await portable_svc.check()
    assert st1.update_available is True
    assert st1.latest_version == "1.2.0"
    assert st1.can_auto_update is False
    assert calls == 1

    # Cached within TTL unless force=True.
    st2 = await portable_svc.check()
    assert st2.latest_version == "1.2.0"
    assert calls == 1
    await portable_svc.check(force=True)
    assert calls == 2

    with pytest.raises(upd.UpdateError, match="Portable"):
        await portable_svc.start_install()


async def test_check_ignores_draft_and_handles_404_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    info = upd.InstallInfo(kind=upd.InstallKind.SOURCE, can_auto_update=False, reason="source")

    draft_svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=info,
        fetch_release=lambda: _release_payload(tag="v2.0.0", draft=True),
    )
    assert (await draft_svc.check()).state is upd.UpdateState.UP_TO_DATE

    def _raise_404() -> dict[str, Any]:
        raise urllib.error.HTTPError(
            upd.GITHUB_LATEST_RELEASE_URL,
            404,
            "Not Found",
            {},
            io.BytesIO(b""),  # type: ignore[arg-type]
        )

    no_rel_svc = upd.UpdateService(
        settings=settings, current_version="1.0.0", install_info=info, fetch_release=_raise_404
    )
    st404 = await no_rel_svc.check()
    assert st404.state is upd.UpdateState.UP_TO_DATE
    assert st404.error is None

    def _raise_403() -> dict[str, Any]:
        raise urllib.error.HTTPError(
            upd.GITHUB_LATEST_RELEASE_URL,
            403,
            "Forbidden",
            {},
            io.BytesIO(b""),  # type: ignore[arg-type]
        )

    rl_svc = upd.UpdateService(
        settings=settings, current_version="1.0.0", install_info=info, fetch_release=_raise_403
    )
    st403 = await rl_svc.check()
    assert st403.state is upd.UpdateState.ERROR
    assert "rate limit" in (st403.error or "").lower()


async def test_install_verifies_sha256_stages_and_runs_handoff_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    payload_bytes = b"fake-inno-setup-binary-v1.2.0"
    digest = hashlib.sha256(payload_bytes).hexdigest()
    install_dir = tmp_path / "AppInstall"
    install_dir.mkdir()

    def _fake_download(
        _url: str,
        dest: Path,
        expected: str,
        _cancel: threading.Event,
        on_progress: Any,
    ) -> Path:
        assert expected == digest
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload_bytes)
        on_progress(len(payload_bytes), len(payload_bytes))
        return dest

    svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="setup",
            install_dir=install_dir,
            executable=install_dir / "Corbula.exe",
        ),
        fetch_release=lambda: _release_payload(tag="v1.2.0", setup_digest=digest),
        fetch_bytes=lambda *_a: f"{digest}  Corbula-1.2.0-windows-x64-setup.exe\n".encode(),
        download_file=_fake_download,
    )
    st = await svc.check()
    assert st.can_auto_update is True
    assert st.has_checksum is True

    await svc.start_install()
    if svc._install_task is not None:
        await svc._install_task
    done = svc.status()
    assert done.state is upd.UpdateState.READY_TO_RESTART
    assert done.downloaded_bytes == len(payload_bytes)

    spawned: list[list[str]] = []
    monkeypatch.setattr(upd, "_spawn_update_process", spawned.append)
    assert svc.run_staged_handoff(current_pid=5555) is True
    assert len(spawned) == 1
    assert "/CORBULA_WAIT_PID=5555" in spawned[0]
    assert "/CORBULA_RELAUNCH=1" in spawned[0]
    # Single-use consumption: a second call is a no-op.
    assert svc.run_staged_handoff(current_pid=5555) is False


async def test_install_rejects_missing_or_conflicting_checksum(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    info = upd.InstallInfo(
        kind=upd.InstallKind.WINDOWS_SETUP,
        can_auto_update=True,
        reason="setup",
        install_dir=tmp_path,
    )

    no_hash_svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=info,
        fetch_release=lambda: _release_payload(tag="v1.2.0", setup_digest=None, include_sums=False),
    )
    st = await no_hash_svc.check()
    assert st.update_available is True
    assert st.has_checksum is False
    assert st.can_auto_update is False
    with pytest.raises(upd.UpdateIntegrityError):
        await no_hash_svc.start_install()

    conflict_svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=info,
        fetch_release=lambda: _release_payload(tag="v1.2.0", setup_digest="a" * 64),
        fetch_bytes=lambda *_a: f"{'b' * 64}  Corbula-1.2.0-windows-x64-setup.exe\n".encode(),
    )
    await conflict_svc.check()
    await conflict_svc.start_install()
    if conflict_svc._install_task is not None:
        await conflict_svc._install_task
    assert conflict_svc.status().state is upd.UpdateState.ERROR
    assert "mismatch" in (conflict_svc.status().error or "").lower()
    assert conflict_svc.take_pending_update() is None


def test_download_asset_verified_checks_sha256_and_cleans_part_on_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"hello-installer-bytes"
    good_sha = hashlib.sha256(body).hexdigest()

    class _FakeResp(io.BytesIO):
        headers: ClassVar[dict[str, str]] = {"Content-Length": str(len(body))}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            self.close()

    class _FakeOpener:
        def open(self, _req: Any, timeout: float = 0) -> _FakeResp:
            return _FakeResp(body)

    monkeypatch.setattr(upd, "_build_opener", _FakeOpener)
    dest = tmp_path / "updates" / "Corbula-1.2.0-windows-x64-setup.exe"
    url = (
        "https://github.com/marcotag93/Corbula/releases/download/v1.2.0/"
        "Corbula-1.2.0-windows-x64-setup.exe"
    )

    out = upd._download_asset_verified(url, dest, good_sha, threading.Event(), lambda _d, _t: None)
    assert out == dest
    assert dest.read_bytes() == body

    bad_dest = tmp_path / "updates" / "bad.exe"
    with pytest.raises(upd.UpdateIntegrityError, match="SHA-256"):
        upd._download_asset_verified(
            url, bad_dest, "0" * 64, threading.Event(), lambda _d, _t: None
        )
    assert not bad_dest.exists()
    assert not list((tmp_path / "updates").glob("*.part"))


async def test_cancel_install_and_startup_sweep_and_open_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    stale = settings.updates_dir / "old-installer.exe"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")

    started = threading.Event()

    def _blocking_download(
        _url: str,
        _dest: Path,
        _expected: str,
        cancel_event: threading.Event,
        _on_progress: Any,
    ) -> Path:
        started.set()
        cancel_event.wait(timeout=5.0)
        raise upd.UpdateCancelledError("cancelled")

    svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="setup",
            install_dir=tmp_path,
        ),
        fetch_release=lambda: _release_payload(
            tag="v1.2.0", setup_digest="a" * 64, include_sums=False
        ),
        download_file=_blocking_download,
    )
    await svc.startup_sweep()
    assert not stale.exists()

    await svc.check()
    await svc.start_install()
    await asyncio.to_thread(started.wait, 2.0)
    cancelled = await svc.cancel_install()
    assert cancelled.state is upd.UpdateState.AVAILABLE
    assert svc.take_pending_update() is None

    opened_urls: list[str] = []
    monkeypatch.setattr(upd, "_open_release_in_browser", lambda u: opened_urls.append(u) or True)
    opened, url = await svc.open_release_page()
    assert opened is True
    assert url == "https://github.com/marcotag93/Corbula/releases/tag/v1.2.0"
    assert opened_urls == [url]

    monkeypatch.setattr(upd, "_open_release_in_browser", lambda _u: False)
    opened_fail, url_fail = await svc.open_release_page()
    assert opened_fail is False
    assert url_fail == "https://github.com/marcotag93/Corbula/releases/tag/v1.2.0"


async def test_run_staged_handoff_re_verifies_sha256_and_rejects_tampered_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    payload_bytes = b"genuine-installer-v1.2.0"
    digest = hashlib.sha256(payload_bytes).hexdigest()
    install_dir = tmp_path / "AppInstall"
    install_dir.mkdir()

    def _fake_download(
        _url: str,
        dest: Path,
        _expected: str,
        _cancel: threading.Event,
        on_progress: Any,
    ) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload_bytes)
        on_progress(len(payload_bytes), len(payload_bytes))
        return dest

    svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="setup",
            install_dir=install_dir,
            executable=install_dir / "Corbula.exe",
        ),
        fetch_release=lambda: _release_payload(
            tag="v1.2.0", setup_digest=digest, include_sums=False
        ),
        download_file=_fake_download,
    )
    await svc.check()
    await svc.start_install()
    if svc._install_task is not None:
        await svc._install_task

    staged = settings.updates_dir / "Corbula-1.2.0-windows-x64-setup.exe"
    assert staged.is_file()
    # Tamper with the staged installer between verification and handoff.
    staged.write_bytes(b"tampered-installer-bytes")

    spawned: list[list[str]] = []
    monkeypatch.setattr(upd, "_spawn_update_process", spawned.append)
    assert svc.run_staged_handoff(current_pid=9999) is False
    assert spawned == []
    assert not staged.exists()


async def test_cancel_install_does_not_block_behind_stalled_check_or_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    check_started = threading.Event()
    release_check = threading.Event()

    def _slow_check() -> dict[str, Any]:
        check_started.set()
        release_check.wait(timeout=5.0)
        return _release_payload(tag="v1.2.0", setup_digest="a" * 64, include_sums=False)

    download_started = threading.Event()
    release_download = threading.Event()

    def _stalled_download(
        _url: str,
        dest: Path,
        _expected: str,
        _cancel: threading.Event,
        _on_progress: Any,
    ) -> Path:
        download_started.set()
        # Ignore cancel_event to simulate a stalled socket read.
        release_download.wait(timeout=5.0)
        return dest

    svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="setup",
            install_dir=tmp_path,
        ),
        fetch_release=_slow_check,
        download_file=_stalled_download,
    )
    try:
        # 1. cancel_install() must return immediately even while check() is stalled.
        check_task = asyncio.create_task(svc.check(force=True))
        await asyncio.to_thread(check_started.wait, 2.0)
        await asyncio.wait_for(svc.cancel_install(), timeout=0.5)
        release_check.set()
        await check_task

        # 2. cancel_install() must return promptly even if the download socket ignores cancel_event.
        await svc.start_install()
        await asyncio.to_thread(download_started.wait, 2.0)
        cancelled = await asyncio.wait_for(svc.cancel_install(), timeout=1.5)
        assert cancelled.state is upd.UpdateState.AVAILABLE
        assert svc.take_pending_update() is None
    finally:
        release_check.set()
        release_download.set()


async def test_check_404_clears_stale_release_and_429_reports_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    info = upd.InstallInfo(
        kind=upd.InstallKind.WINDOWS_SETUP,
        can_auto_update=True,
        reason="setup",
        install_dir=tmp_path,
    )
    mode = ["ok"]

    def _fetch() -> dict[str, Any]:
        if mode[0] == "ok":
            return _release_payload(tag="v1.2.0", setup_digest="a" * 64, include_sums=False)
        code = 404 if mode[0] == "404" else 429
        raise urllib.error.HTTPError(
            upd.GITHUB_LATEST_RELEASE_URL,
            code,
            "Err",
            {},
            io.BytesIO(b""),  # type: ignore[arg-type]
        )

    svc = upd.UpdateService(
        settings=settings, current_version="1.0.0", install_info=info, fetch_release=_fetch
    )
    st1 = await svc.check(force=True)
    assert st1.update_available is True
    assert st1.latest_version == "1.2.0"

    mode[0] = "404"
    st404 = await svc.check(force=True)
    assert st404.state is upd.UpdateState.UP_TO_DATE
    assert st404.update_available is False
    assert st404.latest_version is None

    mode[0] = "429"
    st429 = await svc.check(force=True)
    assert st429.state is upd.UpdateState.ERROR
    assert "rate limit" in (st429.error or "").lower()


async def test_start_install_rejects_oversized_asset_and_clean_env_strips_pyinstaller_ld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, monkeypatch)
    oversized = _release_payload(tag="v1.2.0", setup_digest="a" * 64, include_sums=False)
    oversized["assets"][0]["size"] = upd.MAX_ASSET_BYTES + 1
    svc = upd.UpdateService(
        settings=settings,
        current_version="1.0.0",
        install_info=upd.InstallInfo(
            kind=upd.InstallKind.WINDOWS_SETUP,
            can_auto_update=True,
            reason="setup",
            install_dir=tmp_path,
        ),
        fetch_release=lambda: oversized,
    )
    await svc.check(force=True)
    with pytest.raises(upd.UpdateIntegrityError, match="maximum allowed size"):
        await svc.start_install()

    monkeypatch.setattr(upd.sys, "platform", "linux")
    monkeypatch.setattr(upd.sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/corbula/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    cleaned = upd._clean_subprocess_env()
    assert cleaned is not None
    assert "LD_LIBRARY_PATH" not in cleaned

    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/local/lib")
    restored = upd._clean_subprocess_env()
    assert restored is not None
    assert restored["LD_LIBRARY_PATH"] == "/usr/local/lib"
