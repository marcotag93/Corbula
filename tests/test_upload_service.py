"""Service-layer tests for uploads into a folder's bound channel."""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import BinaryIO

import pytest

from corbula.db.session import Database
from corbula.services.folder_service import FolderService
from corbula.services.storage_service import StorageUsageView
from corbula.services.upload_service import (
    FileTooLargeError,
    StorageLimitExceededError,
    UploadChannelNotSetError,
    UploadService,
    upload_progress,
)

pytestmark = pytest.mark.asyncio


class _FakeStorage:
    """Reports a fixed usage instead of scanning folders / Telegram."""

    def __init__(self, used: int = 0, limit: int = 0) -> None:
        self._used = used
        self._limit = limit

    async def usage(self) -> StorageUsageView:
        free = None if self._limit <= 0 else max(self._limit - self._used, 0)
        return StorageUsageView(
            used_bytes=self._used,
            limit_bytes=self._limit,
            free_bytes=free,
            low=self._limit > 0 and free is not None and free <= 0,
            over=self._limit > 0 and self._used >= self._limit,
        )


class _FakeWriter:
    """Records uploads instead of touching Telegram."""

    def __init__(self, max_upload: int = 4 * 1024**3) -> None:
        self.calls: list[tuple[int, bytes, str]] = []
        self._next_id = 1000
        self._max_upload = max_upload

    async def max_upload_size(self, refresh: bool = False) -> int:
        return self._max_upload

    async def upload_file(
        self,
        chat_id: int,
        stream: BinaryIO,
        file_name: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        self.calls.append((chat_id, stream.read(), file_name))
        self._next_id += 1
        return self._next_id


async def test_upload_sends_to_bound_channel_and_links(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Uploads")
    await folders.set_upload_channel(folder.id, 4242)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"hello"), "note.txt", 5)

    assert writer.calls == [(4242, b"hello", "note.txt")]
    assert result.chat_id == 4242
    assert result.item is not None
    assert result.item.message_id == result.message_id

    items = await folders.list_items(folder.id)
    assert [(i.chat_id, i.message_id) for i in items] == [(4242, result.message_id)]


async def test_upload_inherits_channel_from_parent(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    parent = await folders.create_folder(name="Parent")
    child = await folders.create_folder(name="Child", parent_id=parent.id)
    await folders.set_upload_channel(parent.id, 99)

    result = await service.upload_to_folder(child.id, io.BytesIO(b"x"), "x.bin", 1)
    assert result.chat_id == 99


async def test_upload_without_channel_raises(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="NoChannel")
    with pytest.raises(UploadChannelNotSetError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"data"), "f.txt", 4)
    assert writer.calls == []


async def test_upload_rejects_oversize_file(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter(max_upload=8)
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Big")
    await folders.set_upload_channel(folder.id, 7)

    with pytest.raises(FileTooLargeError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 16), "big.bin", 16)
    assert writer.calls == []


async def test_upload_refreshes_cap_on_oversize(db: Database) -> None:
    """A mid-session Premium upgrade is picked up via the refresh re-check."""
    folders = FolderService(db=db)
    writer = _UpgradingWriter(stale=8, upgraded=64)
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Upgraded")
    await folders.set_upload_channel(folder.id, 11)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 16), "ok.bin", 16)

    assert writer.refreshed is True
    assert result.chat_id == 11
    assert writer.calls and writer.calls[0][2] == "ok.bin"


class _UpgradingWriter:
    """Returns a small cap first, then a larger one when refreshed."""

    def __init__(self, stale: int, upgraded: int) -> None:
        self.calls: list[tuple[int, bytes, str]] = []
        self._stale = stale
        self._upgraded = upgraded
        self.refreshed = False

    async def max_upload_size(self, refresh: bool = False) -> int:
        if refresh:
            self.refreshed = True
            return self._upgraded
        return self._stale

    async def upload_file(
        self,
        chat_id: int,
        stream: BinaryIO,
        file_name: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        self.calls.append((chat_id, stream.read(), file_name))
        return 7001


class _ProgressWriter(_FakeWriter):
    """Invokes the progress callback and snapshots the registry mid-upload."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token
        self.mid: tuple[int, int] | None = None

    async def upload_file(
        self,
        chat_id: int,
        stream: BinaryIO,
        file_name: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        assert progress is not None
        progress(512, 1024)
        self.mid = upload_progress(self._token)
        return await super().upload_file(chat_id, stream, file_name)


async def test_upload_reports_progress_and_cleans_up(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _ProgressWriter(token="tok-1")
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Progress")
    await folders.set_upload_channel(folder.id, 8)

    await service.upload_to_folder(
        folder.id, io.BytesIO(b"x" * 4), "p.bin", 4, progress_token="tok-1"
    )

    assert writer.mid == (512, 1024)
    assert upload_progress("tok-1") == (0, 0)  # cleared after the upload


async def test_upload_without_token_passes_no_callback(db: Database) -> None:
    folders = FolderService(db=db)

    class _NoCallbackWriter(_FakeWriter):
        async def upload_file(
            self,
            chat_id: int,
            stream: BinaryIO,
            file_name: str,
            progress: Callable[[int, int], None] | None = None,
        ) -> int:
            assert progress is None
            return await super().upload_file(chat_id, stream, file_name)

    writer = _NoCallbackWriter()
    service = UploadService(writer=writer, folders=folders, storage=_FakeStorage())  # type: ignore[arg-type]

    folder = await folders.create_folder(name="NoToken")
    await folders.set_upload_channel(folder.id, 9)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"y"), "q.bin", 1)
    assert result.chat_id == 9


async def test_upload_blocked_over_storage_limit(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=90, limit=100)
    service = UploadService(writer=writer, folders=folders, storage=storage)  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Capped")
    await folders.set_upload_channel(folder.id, 3)

    with pytest.raises(StorageLimitExceededError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 20), "big.bin", 20)
    assert writer.calls == []


async def test_upload_allowed_under_storage_limit(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=10, limit=100)
    service = UploadService(writer=writer, folders=folders, storage=storage)  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Room")
    await folders.set_upload_channel(folder.id, 4)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 20), "ok.bin", 20)
    assert result.chat_id == 4
    assert writer.calls and writer.calls[0][2] == "ok.bin"


async def test_upload_unlimited_storage_never_blocks(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=10**12, limit=0)  # 0 = unlimited
    service = UploadService(writer=writer, folders=folders, storage=storage)  # type: ignore[arg-type]

    folder = await folders.create_folder(name="Free")
    await folders.set_upload_channel(folder.id, 5)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 99), "ok.bin", 99)
    assert result.chat_id == 5
