"""The *only* write-capable Telegram surface.

Everything else in the app is strictly read-only (see ``readers.py`` and
``tests/test_no_mutation.py``). Uploading content into a user-owned channel is
the single sanctioned mutation: it appends a new message, it never edits,
deletes, forwards or pins. The guard test allowlists ``send_file`` here and
nowhere else.
"""

from __future__ import annotations

import io
import logging
from collections.abc import Callable
from typing import BinaryIO

from telethon.tl.types import DocumentAttributeFilename

from .client import TelegramClientManager, get_client_manager

logger = logging.getLogger(__name__)

_GIB = 1024**3
# Telegram's per-file upload cap: 2 GiB on a free account, 4 GiB with Premium.
FREE_MAX_UPLOAD = 2 * _GIB
PREMIUM_MAX_UPLOAD = 4 * _GIB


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
    """Append-only Telegram write surface (upload a file to a channel)."""

    def __init__(self, manager: TelegramClientManager | None = None) -> None:
        self._manager = manager or get_client_manager()
        self._max_upload: int | None = None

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
            me = await client.get_me()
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
        message = await client.send_file(
            entity=chat_id,
            file=stream,
            attributes=[DocumentAttributeFilename(file_name)],
            progress_callback=progress,
        )
        logger.info("Uploaded %s to chat %s", file_name, chat_id)
        return int(message.id)
