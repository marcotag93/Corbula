"""Telethon client lifecycle.

A single shared `TelegramClient` per process. The session file is held in the
app data dir. The client is started lazily and shut down on app exit.
"""

from __future__ import annotations

import asyncio
import logging
import os
import stat
import sys
import time
from functools import lru_cache
from typing import Final

from telethon import TelegramClient

from ..config import Settings, TelegramCredentials, get_settings

logger = logging.getLogger(__name__)

_DEVICE_MODEL: Final[str] = "Corbula"
_SYSTEM_VERSION: Final[str] = "1.0"
_APP_VERSION: Final[str] = "0.1.0"

# Telethon's SQLiteSession appends '.session'; the journal/WAL sidecars share
# the prefix and hold the same data, so they are tightened too.
_SESSION_GLOB: Final[str] = "session.dat.session*"


def secure_session_file(settings: Settings | None = None) -> None:
    """Tighten permissions on the Telethon session files (full account access).

    The session is the single most sensitive on-disk artifact. On POSIX the
    files are forced to ``0600`` (warning if they were group/world-accessible);
    on Windows they inherit the user-profile ACL, so no action is taken.
    """
    settings = settings or get_settings()
    files = list(settings.data_dir.glob(_SESSION_GLOB))
    if not files:
        return
    if sys.platform == "win32":
        logger.debug("Session file ACL inherited from the user profile (Windows)")
        return
    for path in files:
        mode = path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            logger.warning("Session file %s was group/world-accessible; tightening to 0600", path)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


class FloodGate:
    """Process-wide ``FloodWaitError`` backoff shared by every read surface.

    Telethon raises ``FloodWaitError`` per call, so each surface (thumbnails,
    streaming, the mount) would otherwise hit the wall on its own. Recording the
    wait window centrally lets one storm pause the others: callers ``note`` the
    flood seconds and ``wait`` before issuing further Telegram work.
    """

    def __init__(self) -> None:
        self._until = 0.0

    def note(self, seconds: float) -> None:
        self._until = max(self._until, time.monotonic() + max(seconds, 0.0))

    async def wait(self) -> None:
        delay = self._until - time.monotonic()
        if delay > 0:
            logger.warning("Flood gate: holding Telegram calls for %.1fs", delay)
            await asyncio.sleep(delay)


class TelegramClientManager:
    """Owns the single `TelegramClient` instance and its lifecycle."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._client: TelegramClient | None = None
        self._lock = asyncio.Lock()
        self.flood_gate = FloodGate()

    async def get(self) -> TelegramClient:
        if self._client is not None and self._client.is_connected():
            return self._client
        async with self._lock:
            if self._client is not None and self._client.is_connected():
                return self._client
            self._client = self._build_client()
            await self._client.connect()
            secure_session_file(self._settings)
            logger.info("Telethon client connected")
            return self._client

    def _build_client(self) -> TelegramClient:
        creds = TelegramCredentials.load()
        if creds is None:
            raise RuntimeError(
                "Telegram api_id / api_hash not configured. "
                "Run the first-run wizard or call TelegramCredentials.store()."
            )
        api_id, api_hash = creds
        return TelegramClient(
            session=str(self._settings.session_path),
            api_id=api_id,
            api_hash=api_hash,
            device_model=_DEVICE_MODEL,
            system_version=_SYSTEM_VERSION,
            app_version=_APP_VERSION,
        )

    async def is_authorized(self) -> bool:
        client = await self.get()
        return bool(await client.is_user_authorized())

    async def disconnect(self) -> None:
        if self._client is None:
            return
        try:
            await self._client.disconnect()
        finally:
            self._client = None
            logger.info("Telethon client disconnected")


@lru_cache(maxsize=1)
def get_client_manager() -> TelegramClientManager:
    return TelegramClientManager()
