"""Application configuration and secrets.

Non-sensitive values come from environment variables (or `.env`).
Sensitive values (`api_id`, `api_hash`) live in the OS keyring and are loaded
on demand so they never end up in process env or logs.
"""

from __future__ import annotations

import contextlib
import logging
import os
import stat
import sys
from functools import lru_cache
from pathlib import Path
from typing import Final

import keyring
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

KEYRING_SERVICE: Final[str] = "corbula"
KEYRING_API_ID: Final[str] = "telegram_api_id"
KEYRING_API_HASH: Final[str] = "telegram_api_hash"
KEYRING_SYNC_PASSPHRASE: Final[str] = "sync_passphrase"  # noqa: S105 (keyring entry name)

MIN_API_HASH_LEN: Final[int] = 16
MIN_SYNC_PASSPHRASE_LEN: Final[int] = 8
MAX_SYNC_PASSPHRASE_LEN: Final[int] = 256
MIN_REDACTABLE_PHONE_LEN: Final[int] = 4
LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})


class Settings(BaseSettings):
    """Runtime settings loaded from env / `.env`. Secrets stay in keyring."""

    model_config = SettingsConfigDict(
        env_prefix="CORBULA_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8765, ge=1024, le=65535)
    data_dir: Path = Field(default=Path.home() / ".corbula")
    log_level: str = Field(default="INFO")
    debug: bool = Field(default=False)  # gates diagnostic-only endpoints
    # On-disk thumbnail cache cap (0 = unlimited). Evicted oldest-first.
    thumbs_cache_max_bytes: int = Field(default=500 * 1024 * 1024, ge=0)
    # Max simultaneous thumbnail downloads (FloodWait guard on grid open).
    thumbs_download_concurrency: int = Field(default=3, ge=1)
    # Hard ceiling on a request body before it is spooled (upload guard). Sized
    # above Telegram's Premium 4 GiB per-file limit plus multipart overhead.
    max_upload_bytes: int = Field(default=(4 * 1024 + 64) * 1024 * 1024, ge=1)
    # Automatic startup check against GitHub Releases (set 0 to disable).
    update_check_enabled: bool = Field(default=True)

    @field_validator("host", mode="after")
    @classmethod
    def _validate_loopback_host(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned not in LOOPBACK_HOSTS:
            raise ValueError("host must be a loopback address ('127.0.0.1', 'localhost', or '::1')")
        return cleaned

    @field_validator("data_dir", mode="after")
    @classmethod
    def _expand(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @property
    def session_path(self) -> Path:
        return self.data_dir / "session.dat"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "corbula.sqlite3"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    @property
    def downloads_dir(self) -> Path:
        return self.data_dir / "downloads"

    @property
    def updates_dir(self) -> Path:
        return self.data_dir / "updates"

    @property
    def pid_file(self) -> Path:
        return self.data_dir / "corbula.pid"

    @property
    def database_url(self) -> str:
        return f"sqlite+aiosqlite:///{self.db_path}"

    def ensure_dirs(self) -> None:
        if sys.platform != "win32":
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            with contextlib.suppress(OSError):
                os.chmod(self.data_dir, stat.S_IRWXU)
            for directory in (self.thumbs_dir, self.downloads_dir):
                directory.mkdir(parents=True, exist_ok=True)
        else:
            for directory in (self.data_dir, self.thumbs_dir, self.downloads_dir):
                directory.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings


class TelegramCredentials:
    """Read/write Telegram `api_id` and `api_hash` from the OS keyring."""

    @staticmethod
    def load() -> tuple[int, str] | None:
        api_id = keyring.get_password(KEYRING_SERVICE, KEYRING_API_ID)
        api_hash = keyring.get_password(KEYRING_SERVICE, KEYRING_API_HASH)
        if not api_id or not api_hash:
            return None
        return int(api_id), api_hash

    @staticmethod
    def store(api_id: int, api_hash: str) -> None:
        if api_id <= 0:
            raise ValueError("api_id must be positive")
        if not api_hash or len(api_hash) < MIN_API_HASH_LEN:
            raise ValueError("api_hash looks invalid")
        keyring.set_password(KEYRING_SERVICE, KEYRING_API_ID, str(api_id))
        keyring.set_password(KEYRING_SERVICE, KEYRING_API_HASH, api_hash)

    @staticmethod
    def clear() -> None:
        for key in (KEYRING_API_ID, KEYRING_API_HASH):
            try:
                keyring.delete_password(KEYRING_SERVICE, key)
            except keyring.errors.PasswordDeleteError:
                logger.debug("Keyring entry %s already absent", key)


class SyncPassphraseStore:
    """Read/write the optional end-to-end sync passphrase in the OS keyring."""

    @staticmethod
    def load() -> str | None:
        raw = keyring.get_password(KEYRING_SERVICE, KEYRING_SYNC_PASSPHRASE)
        if not raw:
            return None
        cleaned = raw.strip()
        return cleaned or None

    @staticmethod
    def store(passphrase: str) -> None:
        cleaned = passphrase.strip()
        if len(cleaned) < MIN_SYNC_PASSPHRASE_LEN:
            raise ValueError(
                f"Sync passphrase must be at least {MIN_SYNC_PASSPHRASE_LEN} characters"
            )
        if len(cleaned) > MAX_SYNC_PASSPHRASE_LEN:
            raise ValueError(
                f"Sync passphrase must be at most {MAX_SYNC_PASSPHRASE_LEN} characters"
            )
        keyring.set_password(KEYRING_SERVICE, KEYRING_SYNC_PASSPHRASE, cleaned)

    @staticmethod
    def clear() -> None:
        try:
            keyring.delete_password(KEYRING_SERVICE, KEYRING_SYNC_PASSPHRASE)
        except keyring.errors.PasswordDeleteError:
            logger.debug("Keyring entry %s already absent", KEYRING_SYNC_PASSPHRASE)


def redact_phone(phone: str) -> str:
    """Redact a phone number for log output (keep country + last 2)."""
    cleaned = phone.strip()
    if len(cleaned) <= MIN_REDACTABLE_PHONE_LEN:
        return "***"
    return f"{cleaned[:3]}***{cleaned[-2:]}"
