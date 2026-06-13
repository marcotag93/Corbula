"""Read-only Telegram data access.

This module is the **only** place in the codebase that touches Telethon's
data-access APIs. It deliberately exposes *no* method that can write to
Telegram (no send / edit / delete / forward / pin). The guard test
`tests/test_no_mutation.py` enforces this by grep.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from telethon.errors import FloodWaitError, ServerError, TimedOutError
from telethon.tl.custom.dialog import Dialog
from telethon.tl.custom.message import Message
from telethon.tl.types import MessageMediaWebPage

from .client import TelegramClientManager, get_client_manager

logger = logging.getLogger(__name__)

# Telegram's GetFile requires every chunk to stay within one 1 MiB "part", so a
# download must begin on a 1 MiB boundary (a 4 KiB-aligned offset in the upper
# half of a part otherwise trips LimitInvalidError). See
# https://core.telegram.org/api/files#downloading-files
_DL_PART = 1024 * 1024

# A single Telethon stream can drop mid-file on a transient error (FloodWait,
# connection reset, timeout -> also risk of account restrictions/ban).
# Reopen at the current byte offset a few times so a blip doesn't truncate the
# response (which would under-run Content-Length and fail the open) instead of
# surfacing only after a hard failure.
_DL_MAX_RETRIES = 3
_DL_RETRY_DELAY = 0.5

# Cross-machine sync artifacts: structure write-ahead-log segments uploaded into
# Saved Messages. They are documents, so they are filtered out of media listings
# (and never streamable) by their reserved filename prefix.
SYNC_FILE_PREFIX = ".corbula-sync-"
# Transient classes worth a reopen-and-resume: Telegram flood / server (5xx) /
# timeout, plus network drops (OSError covers ConnectionError) and truncated
# reads. A deterministic error (bad request, expired ref, a bug) propagates at
# once. Kept inclusive so mid-stream blips resume rather than aborting playback.
_DL_TRANSIENT_ERRORS = (
    FloodWaitError,
    ServerError,
    TimedOutError,
    OSError,
    TimeoutError,
    asyncio.IncompleteReadError,
)


@dataclass(slots=True, frozen=True)
class DialogInfo:
    chat_id: int
    title: str
    is_channel: bool
    is_group: bool
    is_user: bool
    is_self: bool
    is_creator: bool
    is_public: bool
    username: str | None
    unread_count: int


@dataclass(slots=True, frozen=True)
class MediaStream:
    mime_type: str
    file_name: str | None
    size: int | None
    chunks: Callable[[int], AsyncGenerator[bytes, None]]


@dataclass(slots=True, frozen=True)
class MessageInfo:
    chat_id: int
    message_id: int
    date_iso: str
    text: str | None
    file_name: str | None
    mime_type: str | None
    size: int | None
    has_thumb: bool
    is_pinned: bool


@dataclass(slots=True, frozen=True)
class MessagePage:
    items: list[MessageInfo]
    next_offset_id: int  # 0 once the channel/search is exhausted


@dataclass(slots=True, frozen=True)
class SyncSegment:
    message_id: int
    file_name: str


class TelegramReader:
    """Read-only Telegram data access surface."""

    _MSG_TTL = 300  # seconds
    _MSG_CACHE_MAX = 1024  # bound the cache so a long session can't grow it forever
    _DIALOGS_TTL = 20  # seconds — short TTL over the full iter_dialogs scan

    def __init__(self, manager: TelegramClientManager | None = None) -> None:
        self._manager = manager or get_client_manager()
        self._msg_cache: dict[tuple[int, int], tuple[float, Message]] = {}
        self._dialogs_cache: dict[tuple[int, bool], tuple[float, list[DialogInfo]]] = {}

    async def _guarded(self, awaitable: Awaitable[Any]) -> Any:
        """Await a Telegram call under the central flood gate.

        Honours any outstanding ``FloodWaitError`` window first, then records a
        fresh one so a storm in one surface backs the others off too.
        """
        await self._manager.flood_gate.wait()
        try:
            return await awaitable
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise

    async def _get_message(self, chat_id: int, message_id: int) -> Message | None:
        key = (chat_id, message_id)
        cached = self._msg_cache.get(key)
        if cached and time.monotonic() - cached[0] < self._MSG_TTL:
            return cached[1]
        client = await self._manager.get()
        msg = await self._guarded(client.get_messages(entity=chat_id, ids=message_id))
        if msg is not None:
            self._cache_message(key, msg)
        return msg

    def _cache_message(self, key: tuple[int, int], msg: Message) -> None:
        now = time.monotonic()
        cache = self._msg_cache
        if len(cache) >= self._MSG_CACHE_MAX:
            for stale in [k for k, (ts, _) in cache.items() if now - ts >= self._MSG_TTL]:
                del cache[stale]
            while len(cache) >= self._MSG_CACHE_MAX:
                del cache[next(iter(cache))]  # evict oldest (insertion order)
        cache[key] = (now, msg)

    async def get_saved_messages(self) -> DialogInfo | None:
        client = await self._manager.get()
        me = await client.get_me()
        if me is None:
            return None
        return DialogInfo(
            chat_id=int(me.id),
            title="Saved Messages",
            is_channel=False,
            is_group=False,
            is_user=True,
            is_self=True,
            is_creator=False,
            is_public=False,
            username=getattr(me, "username", None),
            unread_count=0,
        )

    async def list_dialogs(
        self,
        limit: int = 200,
        owned_channels_only: bool = True,
        force_refresh: bool = False,
    ) -> list[DialogInfo]:
        """List dialogs.

        When ``owned_channels_only`` is true (default), only broadcast
        channels that the signed-in user created are returned — groups,
        supergroups, DMs and Saved Messages are filtered out.

        The full ``iter_dialogs`` scan is cached for ``_DIALOGS_TTL`` so repeated
        sidebar loads don't re-scan every chat; ``force_refresh`` bypasses it.
        """
        key = (limit, owned_channels_only)
        cached = self._dialogs_cache.get(key)
        if not force_refresh and cached and time.monotonic() - cached[0] < self._DIALOGS_TTL:
            return list(cached[1])
        client = await self._manager.get()
        result: list[DialogInfo] = []
        async for dialog in client.iter_dialogs(limit=limit):
            info = _dialog_to_info(dialog)
            if owned_channels_only and not _is_owned_broadcast(info):
                continue
            result.append(info)
        self._dialogs_cache[key] = (time.monotonic(), result)
        return list(result)

    def invalidate_dialogs(self) -> None:
        self._dialogs_cache.clear()

    async def list_chat_page(
        self,
        chat_id: int,
        offset_id: int = 0,
        limit: int = 50,
        media_only: bool = True,
        search: str | None = None,
    ) -> MessagePage:
        # Telegram's ``limit`` caps *raw* messages, so the media-only filter would
        # silently shrink a page. Scan a wider window and collect up to ``limit``
        # media, reporting the id to continue from so the client can page on.
        client = await self._manager.get()
        scan = max(limit * 5, 100)
        items: list[MessageInfo] = []
        scanned = 0
        last_id = 0
        filled = False
        async for msg in client.iter_messages(
            entity=chat_id, offset_id=offset_id, limit=scan, search=search or None
        ):
            scanned += 1
            last_id = msg.id
            if media_only and not _is_uploaded_file(msg):
                continue
            items.append(_message_to_info(msg))
            if len(items) >= limit:
                filled = True
                break
        exhausted = not filled and scanned < scan
        return MessagePage(items=items, next_offset_id=0 if exhausted else last_id)

    async def resolve_message(self, chat_id: int, message_id: int) -> MessageInfo | None:
        msg = await self._get_message(chat_id, message_id)
        if msg is None:
            return None
        return _message_to_info(msg)

    async def download_thumb(self, chat_id: int, message_id: int, dest: Path) -> Path | None:
        client = await self._manager.get()
        msg = await self._get_message(chat_id, message_id)
        if msg is None or not msg.file:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        result = await self._guarded(client.download_media(msg, file=str(dest), thumb=-1))
        return Path(result) if result else None

    async def download_file(
        self,
        chat_id: int,
        message_id: int,
        dest: Path,
        progress_cb: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> Path | None:
        client = await self._manager.get()
        msg = await self._get_message(chat_id, message_id)
        if msg is None or not msg.file:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        result = await self._guarded(
            client.download_media(
                msg, file=str(dest), progress_callback=_wrap_progress(progress_cb)
            )
        )
        return Path(result) if result else None

    async def stream_media(self, chat_id: int, message_id: int) -> MediaStream | None:
        """Stream media bytes without writing a file to disk (read-only).

        ``chunks(offset)`` returns a fresh async iterator starting at exactly
        ``offset`` bytes, so the caller can serve HTTP Range requests for
        seekable audio/video. The download is aligned down to a 1 MiB part
        boundary internally (Telegram's GetFile rule) and the leading bytes are
        dropped, so any ``offset`` is accepted.
        """
        client = await self._manager.get()
        msg = await self._get_message(chat_id, message_id)
        if msg is None or not _is_uploaded_file(msg):
            return None
        file = msg.file

        def _chunks(offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                position = offset  # absolute byte offset delivered so far
                attempts = 0
                while True:
                    base = position - (position % _DL_PART)
                    skip = position - base
                    await self._manager.flood_gate.wait()
                    inner = client.iter_download(msg, offset=base)
                    try:
                        async for chunk in inner:
                            data = chunk
                            if skip:
                                if len(data) <= skip:
                                    skip -= len(data)
                                    continue
                                data = data[skip:]
                                skip = 0
                            position += len(data)
                            yield data
                        return
                    except _DL_TRANSIENT_ERRORS as exc:  # reopen on a transient pull error
                        if isinstance(exc, FloodWaitError):
                            self._manager.flood_gate.note(exc.seconds)
                        attempts += 1
                        if attempts > _DL_MAX_RETRIES:
                            raise
                        logger.warning(
                            "stream_media: retry %d after download error at byte %d: %r",
                            attempts,
                            position,
                            exc,
                        )
                        await asyncio.sleep(_DL_RETRY_DELAY)
                    finally:
                        # Close Telethon's download iterator now (on client
                        # disconnect / viewer close / before a retry) so its
                        # sender connection is released immediately, not on a
                        # delayed GC — otherwise a few opens exhaust the slots.
                        aclose = getattr(inner, "aclose", None)
                        if aclose is not None:
                            with contextlib.suppress(Exception):
                                await aclose()

            return _gen()

        return MediaStream(
            mime_type=file.mime_type or "application/octet-stream",
            file_name=file.name,
            size=file.size,
            chunks=_chunks,
        )

    async def list_sync_segments(
        self, chat_id: int | None = None, min_id: int = 0
    ) -> list[SyncSegment]:
        """List structure-sync WAL segments in the sync chat newer than
        ``min_id``, oldest-first (Telegram message ids are monotonic). ``chat_id``
        defaults to Saved Messages. Read-only.
        """
        client = await self._manager.get()
        target = chat_id if chat_id is not None else await self._self_id(client)
        if target is None:
            return []
        out: list[SyncSegment] = []
        async for msg in self._guarded_iter(
            client.iter_messages(entity=target, min_id=min_id, reverse=True)
        ):
            name = getattr(msg.file, "name", None) if msg.file else None
            if name and name.startswith(SYNC_FILE_PREFIX):
                out.append(SyncSegment(message_id=int(msg.id), file_name=str(name)))
        return out

    async def count_sync_segments(self, chat_id: int | None = None, stop_at: int = 0) -> int:
        """Count structure-sync WAL segments in the sync chat (read-only).

        ``stop_at`` bounds the scan: counting stops once that many segments have
        been seen, so the "is the channel over the prune threshold?" check never
        has to walk the whole history. ``chat_id`` defaults to Saved Messages.
        """
        client = await self._manager.get()
        target = chat_id if chat_id is not None else await self._self_id(client)
        if target is None:
            return 0
        count = 0
        async for msg in self._guarded_iter(client.iter_messages(entity=target, reverse=True)):
            name = getattr(msg.file, "name", None) if msg.file else None
            if name and name.startswith(SYNC_FILE_PREFIX):
                count += 1
                if stop_at and count >= stop_at:
                    break
        return count

    async def download_document_bytes(
        self, message_id: int, chat_id: int | None = None
    ) -> bytes | None:
        """Fully download a small sync-chat document into memory (read-only).

        Used for sync segments; bypasses the media-only listing filter that hides
        sync artifacts. ``chat_id`` defaults to Saved Messages. Returns None if the
        message or its file is gone.
        """
        client = await self._manager.get()
        target = chat_id if chat_id is not None else await self._self_id(client)
        if target is None:
            return None
        msg = await self._guarded(client.get_messages(entity=target, ids=message_id))
        if msg is None or not msg.file:
            return None
        data = await self._guarded(client.download_media(msg, file=bytes))
        return bytes(data) if data is not None else None

    async def _self_id(self, client: Any) -> int | None:
        me = await client.get_me()
        return int(me.id) if me is not None else None

    async def _guarded_iter(self, iterator: Any) -> AsyncGenerator[Any, None]:
        await self._manager.flood_gate.wait()
        try:
            async for item in iterator:
                yield item
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise

    async def download_speed_probe(
        self,
        chat_id: int,
        message_id: int,
        limit_bytes: int,
        request_size: int | None = None,
        max_seconds: float = 5.0,
    ) -> tuple[int, float] | None:
        """Pull until ``limit_bytes`` or ``max_seconds``; return (bytes, seconds).

        Measures raw Telegram download throughput with no player back-pressure.
        The time bound keeps the probe responsive even on very slow links.
        """
        client = await self._manager.get()
        msg = await self._get_message(chat_id, message_id)
        if msg is None or not msg.file:
            return None
        kwargs: dict[str, int] = {}
        if request_size:
            kwargs["request_size"] = request_size

        async def _pull() -> AsyncGenerator[bytes, None]:
            async for chunk in client.iter_download(msg, **kwargs):
                yield chunk

        await self._manager.flood_gate.wait()
        received = 0
        start = time.monotonic()
        gen = _pull()
        try:
            async for chunk in gen:
                received += len(chunk)
                if received >= limit_bytes or time.monotonic() - start >= max_seconds:
                    break
        finally:
            await gen.aclose()
        return received, time.monotonic() - start


def _is_owned_broadcast(info: DialogInfo) -> bool:
    return info.is_channel and not info.is_group and info.is_creator


def _wrap_progress(
    cb: Callable[[int, int], Awaitable[None]] | None,
) -> Callable[[int, int], Any] | None:
    if cb is None:
        return None

    def _inner(received: int, total: int) -> Any:
        return cb(received, total)

    return _inner


def _dialog_to_info(dialog: Dialog) -> DialogInfo:
    entity = dialog.entity
    username = getattr(entity, "username", None)
    return DialogInfo(
        chat_id=int(dialog.id),
        title=str(dialog.name or "(no title)"),
        is_channel=bool(dialog.is_channel),
        is_group=bool(dialog.is_group),
        is_user=bool(dialog.is_user),
        is_self=bool(getattr(entity, "is_self", False)),
        is_creator=bool(getattr(entity, "creator", False)),
        is_public=bool(username),
        username=str(username) if username else None,
        unread_count=int(getattr(dialog, "unread_count", 0) or 0),
    )


def _is_uploaded_file(msg: Message) -> bool:
    """True for a streamable uploaded media file.

    A link-preview (web page) message exposes a ``file`` but its media is a
    ``MessageMediaWebPage``, which ``iter_download`` cannot turn into an
    ``InputFileLocation`` — it is a text post with a preview, not an uploaded
    file, so it is excluded from media listings and not streamable.

    The app's own cross-machine-sync WAL segments (reserved filename prefix) are
    likewise hidden so they never appear as documents in Saved Messages.
    """
    if msg.file is not None:
        name = getattr(msg.file, "name", None)
        if name and name.startswith(SYNC_FILE_PREFIX):
            return False
    return msg.file is not None and not isinstance(msg.media, MessageMediaWebPage)


def _message_to_info(msg: Message) -> MessageInfo:
    file = msg.file
    return MessageInfo(
        chat_id=int(msg.chat_id),
        message_id=int(msg.id),
        date_iso=msg.date.isoformat() if msg.date else "",
        text=msg.message or None,
        file_name=getattr(file, "name", None) if file else None,
        mime_type=getattr(file, "mime_type", None) if file else None,
        size=getattr(file, "size", None) if file else None,
        has_thumb=bool(file and getattr(file, "media", None)),
        is_pinned=bool(getattr(msg, "pinned", False)),
    )
