"""User-facing settings persisted in the local SQLite ``Setting`` table."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..config import Settings, get_settings
from ..db.repositories import SettingRepo
from ..db.session import Database, get_database
from . import sync_log

KEY_DOWNLOADS_DIR = "downloads_dir"
KEY_AUTH_PERSIST_DAYS = "auth_persist_days"
KEY_AUTH_LAST_LOGIN = "auth_last_login"
KEY_HIDDEN_CHANNELS = "hidden_channels"
KEY_CHANNEL_ORDER = "channel_order"
KEY_CHANNEL_COLORS = "channel_colors"
KEY_MOUNT_DRIVE = "mount_drive"
KEY_AUTO_MOUNT = "auto_mount"
KEY_STORAGE_LIMIT_BYTES = "storage_limit_bytes"
KEY_PREFERRED_PLAYER = "preferred_player"

DEFAULT_AUTH_PERSIST_DAYS = 30
MAX_AUTH_PERSIST_DAYS = 365
_IS_WINDOWS = sys.platform == "win32"
# Drive letter on Windows; mount directory on POSIX (created at mount time).
DEFAULT_MOUNT_DRIVE = "T:" if _IS_WINDOWS else str(Path.home() / "CorbulaDrive")
DEFAULT_AUTO_MOUNT = False
DEFAULT_STORAGE_LIMIT_BYTES = 50 * 1024**3  # 50 GiB; 0 = unlimited
MAX_STORAGE_LIMIT_BYTES = 1 << 50  # 1 PiB
STORAGE_LOW_BYTES = 10 * 1024**3  # warn when free drops below ~10 GiB
DEFAULT_PREFERRED_PLAYER = "builtin"
PREFERRED_PLAYERS = frozenset({"builtin", "vlc", "frame", "mpv", "iina"})
_DRIVE_RE = re.compile(r"[A-Za-z]:")
_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")


@dataclass(slots=True, frozen=True)
class DownloadsPathView:
    path: str
    default_path: str
    is_custom: bool


@dataclass(slots=True, frozen=True)
class AuthPersistenceView:
    days: int
    last_login_iso: str | None


class SettingsService:
    """Read / write user-configurable settings.

    The default download directory comes from :class:`Settings`. The user may
    override it; the override lives in the ``settings`` table so it survives
    restarts without touching env or disk config.
    """

    def __init__(
        self,
        db: Database | None = None,
        settings: Settings | None = None,
        on_sync_op: Callable[[], None] | None = None,
    ) -> None:
        self._db = db or get_database()
        self._settings = settings or get_settings()
        self._on_sync_op = on_sync_op

    def _notify_sync_op(self) -> None:
        if self._on_sync_op is not None:
            self._on_sync_op()

    async def get_downloads_path(self) -> DownloadsPathView:
        default_path = str(self._settings.downloads_dir)
        async with self._db.session() as session:
            stored = await SettingRepo(session).get(KEY_DOWNLOADS_DIR)
        return DownloadsPathView(
            path=stored or default_path,
            default_path=default_path,
            is_custom=bool(stored),
        )

    async def set_downloads_path(self, path: str | None) -> DownloadsPathView:
        """Persist a new downloads path or clear the override when ``path`` is None."""
        async with self._db.session() as session:
            repo = SettingRepo(session)
            if path is None or path.strip() == "":
                await repo.delete(KEY_DOWNLOADS_DIR)
            else:
                if "\x00" in path:
                    raise ValueError("Downloads path contains invalid characters")
                raw_path = Path(path.strip()).expanduser()
                if not raw_path.is_absolute():
                    raise ValueError("Downloads path must be an absolute path")
                resolved = raw_path.resolve(strict=False)
                if resolved == Path(resolved.anchor):
                    raise ValueError("Downloads path must not be the filesystem root")
                if resolved == self._settings.data_dir:
                    raise ValueError("Downloads path must not be the application data directory")
                if resolved.exists() and not resolved.is_dir():
                    raise ValueError("Downloads path must be a directory")
                resolved.mkdir(parents=True, exist_ok=True)
                await repo.set(KEY_DOWNLOADS_DIR, str(resolved))
        return await self.get_downloads_path()

    async def resolve_downloads_dir(self) -> Path:
        view = await self.get_downloads_path()
        target = Path(view.path)
        target.mkdir(parents=True, exist_ok=True)
        return target

    async def get_auth_persistence(self) -> AuthPersistenceView:
        async with self._db.session() as session:
            repo = SettingRepo(session)
            raw_days = await repo.get(KEY_AUTH_PERSIST_DAYS)
            last = await repo.get(KEY_AUTH_LAST_LOGIN)
        days = _coerce_days(raw_days, DEFAULT_AUTH_PERSIST_DAYS)
        return AuthPersistenceView(days=days, last_login_iso=last)

    async def set_auth_persistence_days(self, days: int) -> AuthPersistenceView:
        if days < 0 or days > MAX_AUTH_PERSIST_DAYS:
            raise ValueError(f"days must be between 0 and {MAX_AUTH_PERSIST_DAYS}")
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_AUTH_PERSIST_DAYS, str(days))
        return await self.get_auth_persistence()

    async def mark_login(self) -> None:
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_AUTH_LAST_LOGIN, datetime.now(UTC).isoformat())

    async def clear_login_timestamp(self) -> None:
        async with self._db.session() as session:
            await SettingRepo(session).delete(KEY_AUTH_LAST_LOGIN)

    async def get_hidden_channels(self) -> list[int]:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_HIDDEN_CHANNELS)
        return _coerce_id_list(raw)

    async def set_channel_hidden(self, chat_id: int, hidden: bool) -> list[int]:
        recorded = False
        async with self._db.write_session() as session:
            repo = SettingRepo(session)
            current = set(_coerce_id_list(await repo.get(KEY_HIDDEN_CHANNELS)))
            if hidden:
                current.add(chat_id)
            else:
                current.discard(chat_id)
            ordered = sorted(current)
            await repo.set(KEY_HIDDEN_CHANNELS, json.dumps(ordered))
            if (await repo.get(sync_log.ENABLED_KEY)) == "1":
                await sync_log.record_setting_upsert(session, KEY_HIDDEN_CHANNELS, ordered)
                recorded = True
        if recorded:
            self._notify_sync_op()
        return ordered

    async def show_all_channels(self) -> list[int]:
        recorded = False
        async with self._db.write_session() as session:
            repo = SettingRepo(session)
            await repo.delete(KEY_HIDDEN_CHANNELS)
            if (await repo.get(sync_log.ENABLED_KEY)) == "1":
                await sync_log.record_setting_upsert(session, KEY_HIDDEN_CHANNELS, [])
                recorded = True
        if recorded:
            self._notify_sync_op()
        return []

    async def get_channel_order(self) -> list[int]:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_CHANNEL_ORDER)
        return _coerce_id_list(raw)

    async def set_channel_order(self, chat_ids: list[int]) -> list[int]:
        ordered = list(dict.fromkeys(chat_ids))
        recorded = False
        async with self._db.write_session() as session:
            repo = SettingRepo(session)
            await repo.set(KEY_CHANNEL_ORDER, json.dumps(ordered))
            if (await repo.get(sync_log.ENABLED_KEY)) == "1":
                await sync_log.record_setting_upsert(session, KEY_CHANNEL_ORDER, ordered)
                recorded = True
        if recorded:
            self._notify_sync_op()
        return ordered

    async def get_channel_colors(self) -> dict[str, str]:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_CHANNEL_COLORS)
        return _coerce_color_map(raw)

    async def set_channel_color(self, chat_id: int, color: str | None) -> dict[str, str]:
        if color is not None and not _COLOR_RE.fullmatch(color):
            raise ValueError("color must be a #RRGGBB hex value")
        recorded = False
        async with self._db.write_session() as session:
            repo = SettingRepo(session)
            current = _coerce_color_map(await repo.get(KEY_CHANNEL_COLORS))
            if color is None:
                current.pop(str(chat_id), None)
            else:
                current[str(chat_id)] = color.lower()
            await repo.set(KEY_CHANNEL_COLORS, json.dumps(current))
            if (await repo.get(sync_log.ENABLED_KEY)) == "1":
                await sync_log.record_setting_upsert(session, KEY_CHANNEL_COLORS, current)
                recorded = True
        if recorded:
            self._notify_sync_op()
        return current

    async def get_mount_drive(self) -> str:
        async with self._db.session() as session:
            stored = await SettingRepo(session).get(KEY_MOUNT_DRIVE)
        return stored or DEFAULT_MOUNT_DRIVE

    async def set_mount_drive(self, drive: str) -> str:
        normalised = normalize_mountpoint(drive)
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_MOUNT_DRIVE, normalised)
        return normalised

    async def get_auto_mount(self) -> bool:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_AUTO_MOUNT)
        if raw is None:
            return DEFAULT_AUTO_MOUNT
        return raw == "1"

    async def set_auto_mount(self, enabled: bool) -> bool:
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_AUTO_MOUNT, "1" if enabled else "0")
        return bool(enabled)

    async def get_storage_limit(self) -> int:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_STORAGE_LIMIT_BYTES)
        return _coerce_limit(raw, DEFAULT_STORAGE_LIMIT_BYTES)

    async def set_storage_limit(self, limit_bytes: int) -> int:
        if limit_bytes < 0 or limit_bytes > MAX_STORAGE_LIMIT_BYTES:
            raise ValueError(f"limit_bytes must be between 0 and {MAX_STORAGE_LIMIT_BYTES}")
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_STORAGE_LIMIT_BYTES, str(limit_bytes))
        return limit_bytes

    async def get_preferred_player(self) -> str:
        async with self._db.session() as session:
            raw = await SettingRepo(session).get(KEY_PREFERRED_PLAYER)
        return _coerce_preferred_player(raw)

    async def set_preferred_player(self, player: str) -> str:
        if player not in PREFERRED_PLAYERS:
            raise ValueError(f"Unsupported video player: {player!r}")
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_PREFERRED_PLAYER, player)
        return player


def normalize_mountpoint(raw: str, *, windows: bool = _IS_WINDOWS) -> str:
    """Validate a mountpoint: a drive letter ('T:') on Windows, an absolute
    directory elsewhere. Raises ``ValueError`` on anything else."""
    cleaned = raw.strip()
    if windows:
        cleaned = cleaned.rstrip("\\")
        if not _DRIVE_RE.fullmatch(cleaned):
            raise ValueError("drive must be a letter followed by ':' (e.g. 'T:')")
        return cleaned.upper()
    if not cleaned:
        raise ValueError("mount folder must be an absolute path")
    path = Path(cleaned).expanduser()
    if not path.is_absolute():
        raise ValueError("mount folder must be an absolute path")
    path = path.resolve(strict=False)
    if path == Path(path.anchor):
        raise ValueError("mount folder must not be the filesystem root")
    return str(path)


def _coerce_id_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[int] = []
    for value in data:
        try:
            out.append(int(value))
        except (ValueError, TypeError):
            continue
    return out


def _coerce_color_map(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, str) and _COLOR_RE.fullmatch(value):
            out[str(key)] = value.lower()
    return out


def _coerce_days(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, min(365, value))


def _coerce_limit(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(0, min(MAX_STORAGE_LIMIT_BYTES, value))


def _coerce_preferred_player(raw: str | None) -> str:
    if raw in PREFERRED_PLAYERS:
        return raw
    return DEFAULT_PREFERRED_PLAYER
