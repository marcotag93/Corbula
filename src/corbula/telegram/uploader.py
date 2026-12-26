"""The *only* write-capable Telegram surface.

Everything else in the app is strictly read-only (see ``readers.py`` and
``tests/test_no_mutation.py``). User data remains append-only (``send_file``
into an owned channel / Saved Messages); private owned sync-channel creation
and scoped sync-segment garbage collection are the sole additional sanctioned
mutations enforced by ``tests/test_no_mutation.py``.
"""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, BinaryIO

from telethon import utils
from telethon.errors import (
    ChannelsTooMuchError,
    ChatAdminRequiredError,
    FloodWaitError,
    UserRestrictedError,
)
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.functions.channels import (
    DeleteMessagesRequest as ChannelDeleteMessagesRequest,
)
from telethon.tl.types import (
    Channel,
    DocumentAttributeFilename,
    InputChannel,
    MessageEmpty,
    MessageMediaWebPage,
)

from .client import TelegramClientManager, get_client_manager
from .readers import (
    MAX_SYNC_SEGMENT_BYTES,
    SYNC_CHANNEL_ABOUT,
    SYNC_CHANNEL_TITLE,
    SYNC_FILE_PREFIX,
    ChatNotAllowedError,
    TelegramReader,
)

logger = logging.getLogger(__name__)

_GIB = 1024**3
# Telegram's per-file upload cap: 2 GiB on a free account, 4 GiB with Premium.
FREE_MAX_UPLOAD = 2 * _GIB
PREMIUM_MAX_UPLOAD = 4 * _GIB
GC_BATCH_LIMIT = 100
_MAX_MTPROTO_MSG_ID = 0x7FFF_FFFF
_SYNC_SEGMENT_NAME_RE = re.compile(r"^\.corbula-sync-e\d{6,}-(?:snap-)?[0-9a-f]{8}\.json\Z")


class SyncChannelCreateError(RuntimeError):
    """Raised when Telegram rejects creating the private sync channel."""


class SyncDeleteNotAllowedError(PermissionError):
    """Raised when sync GC targets anything other than an owned broadcast channel."""


class _NamedStream(io.IOBase):
    """Expose a real ``name`` on a stream that lacks one.

    Telethon's ``get_attributes`` reads ``stream.name`` to derive a filename
    *before* an explicit ``DocumentAttributeFilename`` is applied; an in-memory
    ``SpooledTemporaryFile`` has ``name is None`` and one rolled to disk on
    POSIX is fd-backed (``name`` is an *int*), so ``os.path`` calls raise.
    Subclassing ``io.IOBase`` also lets Telethon's photo-resize restore
    the read position for image uploads; I/O delegates to the wrapped stream.
    """

    def __init__(self, stream: BinaryIO, name: str) -> None:
        super().__init__()
        self._stream = stream
        self.name = name

    def read(self, *args: object) -> bytes:
        return self._stream.read(*args)  # type: ignore[arg-type]

    def readinto(self, buffer: object) -> int:
        return int(self._stream.readinto(buffer))  # type: ignore[attr-defined]

    def seek(self, *args: object) -> int:
        return self._stream.seek(*args)  # type: ignore[arg-type]

    def tell(self) -> int:
        return self._stream.tell()

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True


class TelegramWriter:
    """Scoped Telegram write surface (uploads + owned sync-channel lifecycle)."""

    def __init__(
        self,
        manager: TelegramClientManager | None = None,
        reader: TelegramReader | None = None,
    ) -> None:
        self._manager = manager or get_client_manager()
        self._reader = reader
        self._max_upload: int | None = None

    def clear_cache(self) -> None:
        self._max_upload = None

    async def _guarded(self, awaitable: Awaitable[Any]) -> Any:
        await self._manager.flood_gate.wait()
        try:
            return await awaitable
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise

    async def max_upload_size(self, refresh: bool = False) -> int:
        """Per-file upload cap for this account (Premium raises it to 4 GiB).

        Cached after the first lookup. Pass ``refresh=True`` to re-query (used
        once on an oversize upload, so a mid-session Premium upgrade is picked
        up without a restart). A failed refresh keeps the last known cap.
        """
        if self._max_upload is not None and not refresh:
            return self._max_upload
        try:
            client = await self._manager.get()
            me = await self._guarded(client.get_me())
        except Exception:
            if self._max_upload is not None:
                return self._max_upload  # refresh failed: keep last known cap
            raise
        premium = bool(getattr(me, "premium", False))
        self._max_upload = PREMIUM_MAX_UPLOAD if premium else FREE_MAX_UPLOAD
        return self._max_upload

    async def upload_file(
        self,
        chat_id: int,
        stream: BinaryIO,
        file_name: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """Send ``stream`` to ``chat_id`` as ``file_name``; return the message id.

        Telethon reads the (seekable) stream in parts, so the file is never held
        whole in memory. ``progress`` receives ``(sent, total)`` bytes per part.
        """
        client = await self._manager.get()
        if not isinstance(getattr(stream, "name", None), str):
            stream = _NamedStream(stream, file_name)  # type: ignore[assignment]
        message = await self._guarded(
            client.send_file(
                entity=chat_id,
                file=stream,
                attributes=[DocumentAttributeFilename(file_name)],
                progress_callback=progress,
            )
        )
        logger.info("Uploaded %s to chat %s", file_name, chat_id)
        return int(message.id)

    async def create_sync_channel(
        self,
        *,
        title: str = SYNC_CHANNEL_TITLE,
        about: str = SYNC_CHANNEL_ABOUT,
    ) -> int:
        """Create a private broadcast channel for folder sync; return its marked chat_id."""
        clean_title = title.strip()
        if not clean_title:
            raise SyncChannelCreateError("Sync channel title cannot be empty.")
        client = await self._manager.get()
        try:
            result = await self._guarded(
                client(
                    CreateChannelRequest(
                        title=clean_title,
                        about=about,
                        broadcast=True,
                        megagroup=False,
                    )
                )
            )
        except ChannelsTooMuchError as exc:
            raise SyncChannelCreateError(
                "Cannot create sync channel: Telegram account channel limit reached."
            ) from exc
        except ChatAdminRequiredError as exc:
            raise SyncChannelCreateError(
                "Cannot create sync channel: missing required Telegram permissions."
            ) from exc
        except UserRestrictedError as exc:
            raise SyncChannelCreateError(
                "Cannot create sync channel: Telegram account is restricted from creating channels."
            ) from exc
        chats = getattr(result, "chats", None) or ()
        channel = next(
            (
                c
                for c in chats
                if isinstance(c, Channel) and bool(c.broadcast) and not bool(c.megagroup)
            ),
            None,
        )
        if channel is None:
            raise SyncChannelCreateError(
                "Telegram did not return a broadcast channel when creating the sync channel."
            )
        chat_id = int(utils.get_peer_id(channel))
        if self._reader is not None:
            self._reader.invalidate_dialogs()
        logger.info("Created private sync channel %s (chat_id=%s)", clean_title, chat_id)
        return chat_id

    async def delete_channel_sync_segments(
        self,
        chat_id: int,
        message_ids: Sequence[int],
        *,
        max_bytes: int = MAX_SYNC_SEGMENT_BYTES,
    ) -> int:
        """Delete verified sync-segment documents inside an owned broadcast channel.

        Refuses Saved Messages, DMs, groups, supergroups, non-owned channels,
        and any message that is not a valid bounded ``.corbula-sync-*`` file.
        """
        if isinstance(chat_id, bool):
            raise SyncDeleteNotAllowedError("Invalid chat_id for sync GC.")
        if isinstance(max_bytes, bool) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer.")

        # Layer 1: ownership / allowed-chat gate when reader is wired.
        if self._reader is not None and not await self._reader.is_allowed_chat(chat_id):
            raise ChatNotAllowedError(f"Chat {chat_id} is not allowed for sync GC.")

        # Layer 2: strictly require an owned broadcast channel (never Saved Messages/groups).
        client = await self._manager.get()
        entity = await self._guarded(client.get_entity(chat_id))
        if (
            not isinstance(entity, Channel)
            or not bool(entity.broadcast)
            or bool(entity.megagroup)
            or not bool(entity.creator)
            or bool(entity.left)
            or int(utils.get_peer_id(entity)) != chat_id
        ):
            raise SyncDeleteNotAllowedError(
                "Sync GC is only allowed on an owned broadcast channel."
            )
        input_peer = await self._guarded(client.get_input_entity(entity))
        try:
            input_channel = utils.get_input_channel(input_peer)
        except TypeError as exc:
            raise SyncDeleteNotAllowedError(
                "Sync GC target could not be resolved to an InputChannel."
            ) from exc
        if not isinstance(input_channel, InputChannel) or input_channel.channel_id != entity.id:
            raise SyncDeleteNotAllowedError("Resolved InputChannel does not match target channel.")

        # Layer 3: deduplicate valid 32-bit positive IDs and chunk to MTProto batch cap.
        unique_ids = list(
            dict.fromkeys(
                mid
                for mid in message_ids
                if isinstance(mid, int)
                and not isinstance(mid, bool)
                and 0 < mid <= _MAX_MTPROTO_MSG_ID
            )
        )
        if not unique_ids:
            return 0

        deleted = 0
        for start in range(0, len(unique_ids), GC_BATCH_LIMIT):
            chunk = unique_ids[start : start + GC_BATCH_LIMIT]
            chunk_set = set(chunk)
            # Layer 4: server-side re-verification of every message before delete.
            fetched = await self._guarded(client.get_messages(entity=input_peer, ids=chunk))
            messages = _coerce_fetched_messages(fetched)
            verified_ids: list[int] = []
            seen_verified: set[int] = set()
            for msg in messages:
                mid = _verify_sync_segment_message(msg, chat_id, chunk_set, max_bytes)
                if mid is not None and mid not in seen_verified:
                    seen_verified.add(mid)
                    verified_ids.append(mid)
            if not verified_ids:
                continue
            # Layer 5: channel-scoped protocol delete.
            await self._guarded(
                client(ChannelDeleteMessagesRequest(channel=input_channel, id=verified_ids))
            )
            deleted += len(verified_ids)
        return deleted


def _coerce_fetched_messages(fetched: Any) -> list[Any]:
    if fetched is None:
        return []
    if isinstance(fetched, list | tuple):
        return list(fetched)
    return [fetched]


def _is_valid_sync_segment_file(
    file_obj: Any,
    raw_id: int,
    chat_id: int,
    max_bytes: int,
) -> bool:
    if file_obj is None:
        logger.warning("Refusing to delete message %s in %s: no file attached", raw_id, chat_id)
        return False
    fname = getattr(file_obj, "name", None)
    if (
        not isinstance(fname, str)
        or not fname.startswith(SYNC_FILE_PREFIX)
        or _SYNC_SEGMENT_NAME_RE.fullmatch(fname) is None
    ):
        logger.warning(
            "Refusing to delete message %s in %s: filename %r is not a sync segment",
            raw_id,
            chat_id,
            fname,
        )
        return False
    size = getattr(file_obj, "size", None)
    if (
        size is None
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size < 0
        or size > max_bytes
    ):
        logger.warning(
            "Refusing to delete message %s in %s: invalid or oversized file (%r bytes)",
            raw_id,
            chat_id,
            size,
        )
        return False
    return True


def _verify_sync_segment_message(
    msg: Any,
    chat_id: int,
    requested_ids: set[int],
    max_bytes: int,
) -> int | None:
    if msg is None or isinstance(msg, MessageEmpty) or type(msg).__name__ == "MessageEmpty":
        return None
    raw_id = getattr(msg, "id", None)
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id not in requested_ids:
        logger.critical(
            "Refusing to delete unexpected message id %r in sync channel %s", raw_id, chat_id
        )
        return None
    msg_chat_id = getattr(msg, "chat_id", None)
    if msg_chat_id is not None and (isinstance(msg_chat_id, bool) or msg_chat_id != chat_id):
        logger.critical(
            "Refusing to delete message %s: chat_id mismatch (%r != %s)",
            raw_id,
            msg_chat_id,
            chat_id,
        )
        return None
    if isinstance(getattr(msg, "media", None), MessageMediaWebPage):
        logger.warning("Refusing to delete message %s in %s: webpage media", raw_id, chat_id)
        return None
    if not _is_valid_sync_segment_file(getattr(msg, "file", None), raw_id, chat_id, max_bytes):
        return None
    return raw_id
