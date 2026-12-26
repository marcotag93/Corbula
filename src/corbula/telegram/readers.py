"""Read-only Telegram data access.

This module is the **only** place in the codebase that touches Telethon's
data-access APIs. It deliberately exposes *no* method that can write to
Telegram (no send / edit / delete / forward / pin). The guard test
`tests/test_no_mutation.py` enforces this by grep.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from telethon.errors import FileReferenceExpiredError, FloodWaitError, ServerError, TimedOutError
from telethon.tl.custom.dialog import Dialog
from telethon.tl.custom.message import Message
from telethon.tl.functions.channels import GetFullChannelRequest
from telethon.tl.types import InputMessagesFilterDocument, MessageMediaWebPage

from ..db.models import CachedMessage
from ..db.repositories import CachedMessageRepo
from ..db.session import Database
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
_STREAM_MAX_FLOOD_WAIT = 30.0  # fail fast instead of stalling an interactive stream for hours

# Cross-machine sync artifacts: structure write-ahead-log segments uploaded into
# Saved Messages. They are documents, so they are filtered out of media listings
# (and never streamable) by their reserved filename prefix.
SYNC_FILE_PREFIX = ".corbula-sync-"
MAX_SYNC_SEGMENT_BYTES = 4 * 1024 * 1024
SYNC_CHANNEL_TITLE = "Corbula Sync"
SYNC_CHANNEL_ABOUT_MARKER = "[corbula-sync]"
SYNC_CHANNEL_ABOUT = f"Corbula folder sync storage {SYNC_CHANNEL_ABOUT_MARKER}"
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


class ChatNotAllowedError(PermissionError):
    """Raised when a chat_id is outside owned channels and Saved Messages."""


class DocumentTooLargeError(ValueError):
    """Raised when a downloaded sync document exceeds the allowed byte cap."""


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
    date: datetime | None = None


class TelegramReader:
    """Read-only Telegram data access surface."""

    _MSG_TTL = 300  # seconds
    _MSG_CACHE_MAX = 1024  # bound the cache so a long session can't grow it forever
    _DIALOGS_TTL = 20  # seconds — short TTL over the full iter_dialogs scan
    _BATCH_SIZE = 100  # max message IDs per get_messages RPC

    def __init__(
        self,
        manager: TelegramClientManager | None = None,
        db: Database | None = None,
    ) -> None:
        self._manager = manager or get_client_manager()
        self._db = db
        self._msg_cache: dict[tuple[int, int], tuple[float, Message]] = {}
        self._dialogs_cache: dict[tuple[int, bool], tuple[float, list[DialogInfo]]] = {}
        self._self_chat_id: int | None = None
        self._resolve_lock = asyncio.Lock()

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
        me = await self._guarded(client.get_me())
        if me is None:
            return None
        self._self_chat_id = int(me.id)
        return DialogInfo(
            chat_id=self._self_chat_id,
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
        async for dialog in self._guarded_iter(client.iter_dialogs(limit=limit)):
            info = _dialog_to_info(dialog)
            if owned_channels_only and (
                not _is_owned_broadcast(info) or not _is_owned_broadcast_entity(dialog.entity)
            ):
                continue
            result.append(info)
        self._dialogs_cache[key] = (time.monotonic(), result)
        return list(result)

    def invalidate_message(self, chat_id: int, message_id: int) -> None:
        self._msg_cache.pop((chat_id, message_id), None)

    def flood_wait_remaining(self) -> float:
        return self._manager.flood_gate.remaining()

    def invalidate_dialogs(self) -> None:
        self._dialogs_cache.clear()
        self._self_chat_id = None

    def clear_cache(self) -> None:
        self._msg_cache.clear()
        self._dialogs_cache.clear()
        self._self_chat_id = None

    async def clear_persistent_cache(self) -> None:
        """Clear the SQLite L2 metadata cache (e.g. on logout)."""
        if self._db is None:
            return
        try:
            async with self._db.write_session() as session:
                await CachedMessageRepo(session).clear()
        except (SQLAlchemyError, OSError):
            logger.warning("Failed to clear persistent message cache", exc_info=True)

    async def _l2_get_many(
        self, refs: Sequence[tuple[int, int]]
    ) -> dict[tuple[int, int], MessageInfo]:
        if self._db is None or not refs:
            return {}
        try:
            async with self._db.session() as session:
                rows = await CachedMessageRepo(session).get_many(refs)
        except (SQLAlchemyError, OSError):
            logger.warning("Persistent message cache lookup failed", exc_info=True)
            return {}
        return {key: _cached_to_info(row) for key, row in rows.items()}

    async def _l2_put_many(self, infos: Sequence[MessageInfo]) -> None:
        if self._db is None or not infos:
            return
        payloads = [_info_to_cached(info) for info in infos]
        try:
            async with self._db.write_session() as session:
                await CachedMessageRepo(session).upsert_many(payloads)
        except (SQLAlchemyError, OSError):
            logger.warning("Persistent message cache write failed", exc_info=True)

    async def _l2_delete(self, chat_id: int, message_id: int) -> None:
        if self._db is None:
            return
        try:
            async with self._db.write_session() as session:
                await CachedMessageRepo(session).delete_ref(chat_id, message_id)
        except (SQLAlchemyError, OSError):
            logger.warning("Persistent message cache invalidation failed", exc_info=True)

    async def _l2_delete_many(self, refs: Sequence[tuple[int, int]]) -> None:
        if self._db is None or not refs:
            return
        try:
            async with self._db.write_session() as session:
                await CachedMessageRepo(session).delete_many(refs)
        except (SQLAlchemyError, OSError):
            logger.warning("Persistent message cache batch invalidation failed", exc_info=True)

    async def _fetch_messages_batch(
        self, chat_id: int, message_ids: Sequence[int]
    ) -> dict[int, Message]:
        client = await self._manager.get()
        found: dict[int, Message] = {}
        for i in range(0, len(message_ids), self._BATCH_SIZE):
            chunk = list(message_ids[i : i + self._BATCH_SIZE])
            ids_arg: int | list[int] = chunk[0] if len(chunk) == 1 else chunk
            raw = await self._guarded(client.get_messages(entity=chat_id, ids=ids_arg))
            items = _coerce_message_list(raw)
            for msg in items:
                msg_id = int(msg.id)
                self._cache_message((chat_id, msg_id), msg)
                found[msg_id] = msg
        return found

    async def is_allowed_chat(self, chat_id: int) -> bool:
        """True when ``chat_id`` is Saved Messages or an owned broadcast channel."""
        if self._self_chat_id is None:
            saved = await self.get_saved_messages()
            if saved is not None:
                self._self_chat_id = saved.chat_id
        if self._self_chat_id is not None and chat_id == self._self_chat_id:
            return True
        key = (200, True)
        cached = self._dialogs_cache.get(key)
        was_cached = cached is not None and time.monotonic() - cached[0] < self._DIALOGS_TTL
        dialogs = await self.list_dialogs(owned_channels_only=True, force_refresh=False)
        if any(d.chat_id == chat_id for d in dialogs):
            return True
        if was_cached:
            dialogs = await self.list_dialogs(owned_channels_only=True, force_refresh=True)
            if any(d.chat_id == chat_id for d in dialogs):
                return True
        return False

    async def is_owned_broadcast_channel(self, chat_id: int) -> bool:
        """True when ``chat_id`` is a broadcast channel created by the signed-in user."""
        if isinstance(chat_id, bool):
            return False
        if self._self_chat_id is not None and chat_id == self._self_chat_id:
            return False
        key = (200, True)
        cached = self._dialogs_cache.get(key)
        was_cached = cached is not None and time.monotonic() - cached[0] < self._DIALOGS_TTL
        dialogs = await self.list_dialogs(owned_channels_only=True, force_refresh=False)
        if any(d.chat_id == chat_id and _is_owned_broadcast(d) and not d.is_self for d in dialogs):
            return True
        if was_cached:
            dialogs = await self.list_dialogs(owned_channels_only=True, force_refresh=True)
            if any(
                d.chat_id == chat_id and _is_owned_broadcast(d) and not d.is_self for d in dialogs
            ):
                return True
        return False

    async def find_managed_sync_channel(self) -> int | None:
        """Find an existing private owned ``Corbula Sync`` channel, or return ``None``."""
        dialogs = await self.list_dialogs(owned_channels_only=True, force_refresh=True)
        candidates = [
            d
            for d in dialogs
            if _is_owned_broadcast(d)
            and not d.is_self
            and not d.is_public
            and not d.username
            and d.title.strip() == SYNC_CHANNEL_TITLE
        ]
        if not candidates:
            return None
        client = await self._manager.get()
        matched: list[int] = []
        for dialog in candidates:
            full = await self._guarded(client(GetFullChannelRequest(channel=dialog.chat_id)))
            chats = getattr(full, "chats", None) or ()
            if any(
                bool(getattr(c, "username", None)) or _has_active_collectible_username(c)
                for c in chats
            ):
                continue
            full_chat = getattr(full, "full_chat", None)
            about = getattr(full_chat, "about", None)
            if isinstance(about, str) and SYNC_CHANNEL_ABOUT_MARKER in about:
                matched.append(dialog.chat_id)
        matched = list(dict.fromkeys(matched))
        if not matched:
            return None
        if len(matched) == 1:
            return matched[0]
        # Deterministic tie-breaker across peers: prefer the lowest chat_id that
        # already carries sync segments, then fall back to the lowest chat_id.
        for chat_id in sorted(matched):
            if await self.count_sync_segments(chat_id=chat_id, stop_at=1) > 0:
                return chat_id
        return min(matched)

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
        async for msg in self._guarded_iter(
            client.iter_messages(
                entity=chat_id, offset_id=offset_id, limit=scan, search=search or None
            )
        ):
            scanned += 1
            last_id = msg.id
            if media_only and not _is_uploaded_file(msg):
                continue
            items.append(_message_to_info(msg, chat_id=chat_id))
            if len(items) >= limit:
                filled = True
                break
        exhausted = not filled and scanned < scan
        return MessagePage(items=items, next_offset_id=0 if exhausted else last_id)

    async def _resolve_from_caches(
        self, unique: list[tuple[int, int]]
    ) -> tuple[dict[tuple[int, int], MessageInfo], list[tuple[int, int]]]:
        now = time.monotonic()
        found: dict[tuple[int, int], MessageInfo] = {}
        missing: list[tuple[int, int]] = []
        for key in unique:
            cached = self._msg_cache.get(key)
            if cached and now - cached[0] < self._MSG_TTL:
                found[key] = _message_to_info(cached[1], chat_id=key[0])
            else:
                missing.append(key)
        if missing and self._db is not None:
            l2 = await self._l2_get_many(missing)
            still_missing: list[tuple[int, int]] = []
            for key in missing:
                info = l2.get(key)
                if info is not None:
                    found[key] = info
                else:
                    still_missing.append(key)
            missing = still_missing
        return found, missing

    async def _flush_l2_updates(
        self,
        fetched_infos: list[MessageInfo],
        gone_refs: list[tuple[int, int]],
        *,
        force_refresh: bool,
    ) -> None:
        if fetched_infos:
            await self._l2_put_many(fetched_infos)
        if force_refresh and gone_refs:
            for chat_id, msg_id in gone_refs:
                self.invalidate_message(chat_id, msg_id)
            await self._l2_delete_many(gone_refs)

    async def _resolve_from_telegram(
        self, missing: list[tuple[int, int]], *, force_refresh: bool
    ) -> dict[tuple[int, int], MessageInfo]:
        by_chat: dict[int, list[int]] = {}
        for chat_id, message_id in missing:
            by_chat.setdefault(chat_id, []).append(message_id)
        found: dict[tuple[int, int], MessageInfo] = {}
        fetched_infos: list[MessageInfo] = []
        gone_refs: list[tuple[int, int]] = []
        try:
            for chat_id, msg_ids in by_chat.items():
                msgs = await self._fetch_messages_batch(chat_id, msg_ids)
                for msg_id in msg_ids:
                    msg = msgs.get(msg_id)
                    if msg is not None:
                        info = _message_to_info(msg, chat_id=chat_id)
                        found[(chat_id, msg_id)] = info
                        fetched_infos.append(info)
                    else:
                        gone_refs.append((chat_id, msg_id))
        except Exception:
            await self._flush_l2_updates(fetched_infos, gone_refs, force_refresh=force_refresh)
            raise
        await self._flush_l2_updates(fetched_infos, gone_refs, force_refresh=force_refresh)
        return found

    async def resolve_messages(
        self,
        refs: Sequence[tuple[int, int]],
        *,
        force_refresh: bool = False,
    ) -> dict[tuple[int, int], MessageInfo]:
        """Resolve metadata for many ``(chat_id, message_id)`` refs.

        Checks L1 RAM, then L2 SQLite (``cached_messages``), and batches only
        the remaining misses per ``chat_id`` against Telegram.
        """
        unique = list(dict.fromkeys(refs))
        if not unique:
            return {}
        if force_refresh:
            async with self._resolve_lock:
                return await self._resolve_from_telegram(unique, force_refresh=True)
        found, missing = await self._resolve_from_caches(unique)
        if not missing:
            return found
        async with self._resolve_lock:
            cached_now, still_missing = await self._resolve_from_caches(missing)
            found.update(cached_now)
            if still_missing:
                found.update(await self._resolve_from_telegram(still_missing, force_refresh=False))
        return found

    async def resolve_message(
        self, chat_id: int, message_id: int, *, force_refresh: bool = False
    ) -> MessageInfo | None:
        resolved = await self.resolve_messages([(chat_id, message_id)], force_refresh=force_refresh)
        return resolved.get((chat_id, message_id))

    async def _get_live_message(self, chat_id: int, message_id: int) -> Message | None:
        msg = await self._get_message(chat_id, message_id)
        if msg is None:
            await self._l2_delete(chat_id, message_id)
        return msg

    async def download_thumb(self, chat_id: int, message_id: int, dest: Path) -> Path | None:
        client = await self._manager.get()
        msg = await self._get_live_message(chat_id, message_id)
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
        msg = await self._get_live_message(chat_id, message_id)
        if msg is None or not msg.file:
            return None
        dest.parent.mkdir(parents=True, exist_ok=True)
        result = await self._guarded(
            client.download_media(
                msg, file=str(dest), progress_callback=_wrap_progress(progress_cb)
            )
        )
        return Path(result) if result else None

    async def _refresh_stream_message(self, chat_id: int, message_id: int) -> Message | None:
        self.invalidate_message(chat_id, message_id)
        fresh = await self._get_live_message(chat_id, message_id)
        if fresh is None or not _is_uploaded_file(fresh):
            return None
        return fresh

    async def stream_media(self, chat_id: int, message_id: int) -> MediaStream | None:
        """Stream media bytes without writing a file to disk (read-only).

        ``chunks(offset)`` returns a fresh async iterator starting at exactly
        ``offset`` bytes, so the caller can serve HTTP Range requests for
        seekable audio/video. The download is aligned down to a 1 MiB part
        boundary internally (Telegram's GetFile rule) and the leading bytes are
        dropped, so any ``offset`` is accepted.
        """
        client = await self._manager.get()
        msg = await self._get_live_message(chat_id, message_id)
        if msg is None or not _is_uploaded_file(msg):
            return None
        file = msg.file

        def _chunks(offset: int = 0) -> AsyncGenerator[bytes, None]:
            async def _gen() -> AsyncGenerator[bytes, None]:
                nonlocal msg
                position = offset  # absolute byte offset delivered so far
                attempts = 0
                refreshed_ref = False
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
                    except FileReferenceExpiredError:
                        if refreshed_ref:
                            raise
                        refreshed_ref = True
                        fresh = await self._refresh_stream_message(chat_id, message_id)
                        if fresh is None:
                            raise
                        msg = fresh
                        logger.info(
                            "stream_media: refreshed expired file_reference at byte %d",
                            position,
                        )
                    except _DL_TRANSIENT_ERRORS as exc:  # reopen on a transient pull error
                        if isinstance(exc, FloodWaitError):
                            self._manager.flood_gate.note(exc.seconds)
                            if exc.seconds > _STREAM_MAX_FLOOD_WAIT:
                                raise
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
                        # Close Telethon's download iterator now so its sender
                        # connection is released immediately, not on delayed GC.
                        await _close_async_iter(inner)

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
            client.iter_messages(
                entity=target,
                min_id=min_id,
                reverse=True,
                filter=InputMessagesFilterDocument(),
            )
        ):
            name = getattr(msg.file, "name", None) if msg.file else None
            if name and name.startswith(SYNC_FILE_PREFIX):
                out.append(
                    SyncSegment(
                        message_id=int(msg.id),
                        file_name=str(name),
                        date=_normalize_utc(getattr(msg, "date", None)),
                    )
                )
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
        async for msg in self._guarded_iter(
            client.iter_messages(entity=target, reverse=True, filter=InputMessagesFilterDocument())
        ):
            name = getattr(msg.file, "name", None) if msg.file else None
            if name and name.startswith(SYNC_FILE_PREFIX):
                count += 1
                if stop_at and count >= stop_at:
                    break
        return count

    async def download_document_bytes(
        self,
        message_id: int,
        chat_id: int | None = None,
        *,
        max_bytes: int = MAX_SYNC_SEGMENT_BYTES,
    ) -> bytes | None:
        """Fully download a small sync-chat document into memory (read-only).

        Used for sync segments; bypasses the media-only listing filter that hides
        sync artifacts. ``chat_id`` defaults to Saved Messages. Returns None if the
        message or its file is gone; raises :class:`DocumentTooLargeError` when
        the file exceeds ``max_bytes``.
        """
        client = await self._manager.get()
        target = chat_id if chat_id is not None else await self._self_id(client)
        if target is None:
            return None
        msg = await self._guarded(client.get_messages(entity=target, ids=message_id))
        if msg is None or not msg.file:
            return None
        file_size = getattr(msg.file, "size", None)
        if file_size is not None and int(file_size) > max_bytes:
            raise DocumentTooLargeError(
                f"Sync document {message_id} is {file_size} bytes (max {max_bytes})"
            )
        data = await self._guarded(client.download_media(msg, file=bytes))
        if data is None:
            return None
        raw = bytes(data)
        if len(raw) > max_bytes:
            raise DocumentTooLargeError(
                f"Sync document {message_id} is {len(raw)} bytes (max {max_bytes})"
            )
        return raw

    async def _self_id(self, client: Any) -> int | None:
        me = await self._guarded(client.get_me())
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
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise
        finally:
            await gen.aclose()
        return received, time.monotonic() - start


def _is_owned_broadcast(info: DialogInfo) -> bool:
    return info.is_channel and not info.is_group and info.is_creator


def _is_owned_broadcast_entity(entity: Any) -> bool:
    return getattr(entity, "broadcast", True) is not False and not bool(
        getattr(entity, "left", False)
    )


def _has_active_collectible_username(entity: Any) -> bool:
    return any(bool(getattr(u, "active", True)) for u in (getattr(entity, "usernames", None) or ()))


def _normalize_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _close_async_iter(iterator: Any) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        with contextlib.suppress(Exception):
            await aclose()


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
        is_public=bool(username) or _has_active_collectible_username(entity),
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


def _message_to_info(msg: Message, *, chat_id: int | None = None) -> MessageInfo:
    file = msg.file
    resolved_chat_id = getattr(msg, "chat_id", None)
    if resolved_chat_id is None:
        if chat_id is None:
            raise ValueError("Message is missing chat_id")
        resolved_chat_id = chat_id
    return MessageInfo(
        chat_id=int(resolved_chat_id),
        message_id=int(msg.id),
        date_iso=msg.date.isoformat() if msg.date else "",
        text=msg.message or None,
        file_name=getattr(file, "name", None) if file else None,
        mime_type=getattr(file, "mime_type", None) if file else None,
        size=getattr(file, "size", None) if file else None,
        has_thumb=bool(file and getattr(file, "media", None)),
        is_pinned=bool(getattr(msg, "pinned", False)),
    )


_PREVIEW_TEXT_MAX = 3500
_PREVIEW_JSON_MAX = 4096


def _coerce_message_list(raw: Any) -> list[Message]:
    if raw is None:
        return []
    candidates = raw if isinstance(raw, list | tuple) else [raw]
    out: list[Message] = []
    for item in candidates:
        if item is None or type(item).__name__ == "MessageEmpty":
            continue
        if getattr(item, "id", None) is None:
            continue
        out.append(item)
    return out


def _encode_preview_json(info: MessageInfo) -> str:
    text = info.text[:_PREVIEW_TEXT_MAX] if info.text else None
    payload = {
        "v": 1,
        "text": text,
        "has_thumb": info.has_thumb,
        "is_pinned": info.is_pinned,
        "date_iso": info.date_iso,
    }
    encoded = json.dumps(payload, separators=(",", ":"))
    if len(encoded) <= _PREVIEW_JSON_MAX:
        return encoded
    # Trim escaped unicode text until the JSON fits the column limit.
    limit = _PREVIEW_TEXT_MAX // 2
    while text and len(encoded) > _PREVIEW_JSON_MAX and limit > 0:
        payload["text"] = text[:limit]
        encoded = json.dumps(payload, separators=(",", ":"))
        limit //= 2
    if len(encoded) > _PREVIEW_JSON_MAX:
        payload["text"] = None
        encoded = json.dumps(payload, separators=(",", ":"))
    return encoded


def _info_to_cached(info: MessageInfo) -> CachedMessage:
    parsed_date: datetime | None = None
    if info.date_iso:
        with contextlib.suppress(ValueError):
            parsed_date = datetime.fromisoformat(info.date_iso)
    return CachedMessage(
        chat_id=info.chat_id,
        message_id=info.message_id,
        mime=info.mime_type,
        file_name=info.file_name,
        size=info.size,
        date=parsed_date,
        preview_json=_encode_preview_json(info),
        cached_at=datetime.now(UTC),
    )


def _cached_to_info(row: CachedMessage) -> MessageInfo:
    preview: dict[str, Any] = {}
    if row.preview_json:
        with contextlib.suppress(json.JSONDecodeError, TypeError):
            loaded = json.loads(row.preview_json)
            if isinstance(loaded, dict):
                preview = loaded
    date_iso = preview.get("date_iso")
    if not isinstance(date_iso, str):
        if row.date is not None:
            dt = row.date if row.date.tzinfo is not None else row.date.replace(tzinfo=UTC)
            date_iso = dt.isoformat()
        else:
            date_iso = ""
    text = preview.get("text")
    return MessageInfo(
        chat_id=row.chat_id,
        message_id=row.message_id,
        date_iso=date_iso,
        text=text if isinstance(text, str) else None,
        file_name=row.file_name,
        mime_type=row.mime,
        size=row.size,
        has_thumb=bool(preview.get("has_thumb", False)),
        is_pinned=bool(preview.get("is_pinned", False)),
    )
