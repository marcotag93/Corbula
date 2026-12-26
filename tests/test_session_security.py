"""Telethon session-file permission hardening (`secure_session_file`)."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

from corbula import config as cfg
from corbula.telegram.client import secure_session_file


def _settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> cfg.Settings:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    cfg.get_settings.cache_clear()
    return cfg.get_settings()


def test_no_session_files_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secure_session_file(_settings(tmp_path, monkeypatch))  # must not raise


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX chmod semantics")
def test_tightens_session_perms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(tmp_path, monkeypatch)
    main = settings.data_dir / "session.dat.session"
    journal = settings.data_dir / "session.dat.session-journal"
    main.write_bytes(b"db")
    journal.write_bytes(b"j")
    os.chmod(main, 0o644)
    os.chmod(journal, 0o640)

    secure_session_file(settings)

    assert stat.S_IMODE(main.stat().st_mode) == 0o600
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL no-op")
def test_windows_leaves_files_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(tmp_path, monkeypatch)
    main = settings.data_dir / "session.dat.session"
    main.write_bytes(b"db")

    secure_session_file(settings)

    assert main.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX chmod semantics")
def test_ensure_dirs_sets_0700_on_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "corbula-home"
    monkeypatch.setenv("CORBULA_DATA_DIR", str(target))
    cfg.get_settings.cache_clear()
    settings = cfg.get_settings()
    assert stat.S_IMODE(settings.data_dir.stat().st_mode) == 0o700


@pytest.mark.asyncio
async def test_client_manager_disconnects_stale_client_before_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corbula import __version__
    from corbula.telegram import client as client_mod

    assert __version__ == client_mod._APP_VERSION
    settings = _settings(tmp_path, monkeypatch)
    mgr = client_mod.TelegramClientManager(settings=settings)
    events: list[str] = []

    class _FakeTelethonClient:
        def __init__(self, label: str) -> None:
            self.label = label
            self.connected = False

        def is_connected(self) -> bool:
            return self.connected

        async def connect(self) -> None:
            events.append(f"connect:{self.label}")
            self.connected = True

        async def disconnect(self) -> None:
            events.append(f"disconnect:{self.label}")
            self.connected = False

    built = [_FakeTelethonClient("first"), _FakeTelethonClient("second")]
    monkeypatch.setattr(mgr, "_build_client", lambda: built.pop(0))

    c1 = await mgr.get()
    assert c1.label == "first"  # type: ignore[attr-defined]
    # Simulate dropped connection: next get() must disconnect stale client first.
    c1.connected = False  # type: ignore[attr-defined]

    c2 = await mgr.get()
    assert c2.label == "second"  # type: ignore[attr-defined]
    await mgr.disconnect()

    assert events == [
        "connect:first",
        "disconnect:first",
        "connect:second",
        "disconnect:second",
    ]


@pytest.mark.asyncio
async def test_client_manager_clear_session_disconnects_and_removes_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corbula.telegram import client as client_mod

    settings = _settings(tmp_path, monkeypatch)
    main = settings.data_dir / "session.dat.session"
    wal = settings.data_dir / "session.dat.session-wal"
    keep = settings.data_dir / "corbula.sqlite3"
    main.write_bytes(b"auth-key")
    wal.write_bytes(b"wal")
    keep.write_bytes(b"db")

    mgr = client_mod.TelegramClientManager(settings=settings)
    disconnected = 0

    class _FakeTelethonClient:
        def is_connected(self) -> bool:
            return True

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            nonlocal disconnected
            disconnected += 1

    monkeypatch.setattr(mgr, "_build_client", _FakeTelethonClient)
    await mgr.get()

    await mgr.clear_session()

    assert disconnected == 1
    assert mgr._client is None
    assert not main.exists()
    assert not wal.exists()
    assert keep.exists()
