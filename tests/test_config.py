"""Tests for config & credential handling."""

from __future__ import annotations

from pathlib import Path

import pytest

from corbula import config as cfg


def test_settings_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    cfg.get_settings.cache_clear()
    settings = cfg.get_settings()
    assert settings.data_dir == tmp_path
    assert settings.session_path.parent == tmp_path
    assert settings.database_url.endswith("corbula.sqlite3")
    assert settings.thumbs_dir.exists()


def test_redact_phone() -> None:
    assert cfg.redact_phone("+15551234567") == "+15***67"
    assert cfg.redact_phone("123") == "***"


def test_credentials_validate() -> None:
    with pytest.raises(ValueError):
        cfg.TelegramCredentials.store(0, "x" * 32)
    with pytest.raises(ValueError):
        cfg.TelegramCredentials.store(1234, "short")
