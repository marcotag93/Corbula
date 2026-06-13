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
