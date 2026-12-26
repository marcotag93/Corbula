"""Service-layer tests for uploads into a folder's bound channel."""

from __future__ import annotations

import asyncio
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
    UploadActiveError,
    UploadChannelNotSetError,
    UploadService,
    UploadStatus,
    upload_progress,
)
from corbula.telegram.readers import ChatNotAllowedError

pytestmark = pytest.mark.asyncio


class _FakeReader:
    def __init__(self, allowed: set[int] | None = None) -> None:
        self._allowed = allowed

    async def is_allowed_chat(self, chat_id: int) -> bool:
        if self._allowed is None:
            return True
        return chat_id in self._allowed


class _FakeStorage:
    """Reports a fixed usage instead of scanning folders / Telegram."""

    def __init__(self, used: int = 0, limit: int = 0) -> None:
        self._used = used
        self._limit = limit
        self.invalidations = 0

    def invalidate(self) -> None:
        self.invalidations += 1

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
    storage = _FakeStorage()
    service = UploadService(
        writer=writer, folders=folders, storage=storage, reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Uploads")
    await folders.set_upload_channel(folder.id, 4242)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"hello"), "note.txt", 5)

    assert writer.calls == [(4242, b"hello", "note.txt")]
    assert result.chat_id == 4242
    assert result.item is not None
    assert result.item.message_id == result.message_id
    assert storage.invalidations == 1

    items = await folders.list_items(folder.id)
    assert [(i.chat_id, i.message_id) for i in items] == [(4242, result.message_id)]


async def test_upload_inherits_channel_from_parent(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

    parent = await folders.create_folder(name="Parent")
    child = await folders.create_folder(name="Child", parent_id=parent.id)
    await folders.set_upload_channel(parent.id, 99)

    result = await service.upload_to_folder(child.id, io.BytesIO(b"x"), "x.bin", 1)
    assert result.chat_id == 99


async def test_upload_without_channel_raises(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="NoChannel")
    with pytest.raises(UploadChannelNotSetError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"data"), "f.txt", 4)
    assert writer.calls == []


async def test_upload_rejects_disallowed_channel(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    service = UploadService(
        writer=writer,  # type: ignore[arg-type]
        folders=folders,
        storage=_FakeStorage(),  # type: ignore[arg-type]
        reader=_FakeReader(allowed={100}),  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Foreign")
    await folders.set_upload_channel(folder.id, 999)

    with pytest.raises(ChatNotAllowedError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"secret"), "f.txt", 6)
    assert writer.calls == []


async def test_upload_rejects_oversize_file(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter(max_upload=8)
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Big")
    await folders.set_upload_channel(folder.id, 7)

    with pytest.raises(FileTooLargeError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 16), "big.bin", 16)
    assert writer.calls == []


async def test_upload_refreshes_cap_on_oversize(db: Database) -> None:
    """A mid-session Premium upgrade is picked up via the refresh re-check."""
    folders = FolderService(db=db)
    writer = _UpgradingWriter(stale=8, upgraded=64)
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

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
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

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
    service = UploadService(
        writer=writer, folders=folders, storage=_FakeStorage(), reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="NoToken")
    await folders.set_upload_channel(folder.id, 9)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"y"), "q.bin", 1)
    assert result.chat_id == 9


async def test_upload_blocked_over_storage_limit(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=90, limit=100)
    service = UploadService(
        writer=writer, folders=folders, storage=storage, reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Capped")
    await folders.set_upload_channel(folder.id, 3)

    with pytest.raises(StorageLimitExceededError):
        await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 20), "big.bin", 20)
    assert writer.calls == []


async def test_upload_allowed_under_storage_limit(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=10, limit=100)
    service = UploadService(
        writer=writer, folders=folders, storage=storage, reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Room")
    await folders.set_upload_channel(folder.id, 4)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 20), "ok.bin", 20)
    assert result.chat_id == 4
    assert writer.calls and writer.calls[0][2] == "ok.bin"


async def test_upload_unlimited_storage_never_blocks(db: Database) -> None:
    folders = FolderService(db=db)
    writer = _FakeWriter()
    storage = _FakeStorage(used=10**12, limit=0)  # 0 = unlimited
    service = UploadService(
        writer=writer, folders=folders, storage=storage, reader=_FakeReader()  # type: ignore[arg-type]
    )

    folder = await folders.create_folder(name="Free")
    await folders.set_upload_channel(folder.id, 5)

    result = await service.upload_to_folder(folder.id, io.BytesIO(b"x" * 99), "ok.bin", 99)
    assert result.chat_id == 5


async def test_uploads_are_serialized_and_track_mount_progress(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Queue")
    await folders.set_upload_channel(folder.id, 77)

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    active_count = 0
    max_concurrent = 0
    seen_progress: list[bool] = []

    class _SerialWriter(_FakeWriter):
        async def upload_file(
            self,
            chat_id: int,
            stream: BinaryIO,
            file_name: str,
            progress: Callable[[int, int], None] | None = None,
        ) -> int:
            nonlocal active_count, max_concurrent
            active_count += 1
            max_concurrent = max(max_concurrent, active_count)
            seen_progress.append(progress is not None)
            try:
                if file_name == "mount.bin":
                    assert progress is not None
                    progress(5, 10)
                    first_started.set()
                    await release_first.wait()
                elif progress is not None:
                    progress(10, 10)
                return await super().upload_file(chat_id, stream, file_name)
            finally:
                active_count -= 1

    service = UploadService(
        writer=_SerialWriter(),  # type: ignore[arg-type]
        folders=folders,
        storage=_FakeStorage(),  # type: ignore[arg-type]
        reader=_FakeReader(),  # type: ignore[arg-type]
    )

    t1 = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"0123456789"), "mount.bin", 10, source="mount"
        )
    )
    await first_started.wait()
    assert service.active_mount_uploads() == 1
    t2 = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"abcdefghij"), "gui.bin", 10, progress_token="gui-tok"
        )
    )
    deadline = asyncio.get_running_loop().time() + 2.0
    while len(service.list_jobs()) < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    jobs_mid = {j.file_name: j for j in service.list_jobs()}
    assert jobs_mid["mount.bin"].status is UploadStatus.RUNNING
    assert jobs_mid["mount.bin"].source == "mount"
    assert jobs_mid["mount.bin"].sent == 5
    assert jobs_mid["gui.bin"].status is UploadStatus.QUEUED

    with pytest.raises(UploadActiveError):
        service.remove(jobs_mid["mount.bin"].id)

    release_first.set()
    await asyncio.gather(t1, t2)

    assert max_concurrent == 1
    assert seen_progress == [True, True]
    assert service.active_mount_uploads() == 0
    assert service.clear_finished() == 2
    assert service.list_jobs() == []


async def test_upload_cancel_and_remove_lifecycle(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="Cancel")
    await folders.set_upload_channel(folder.id, 88)

    started = asyncio.Event()

    class _BlockingWriter(_FakeWriter):
        async def upload_file(
            self,
            chat_id: int,
            stream: BinaryIO,
            file_name: str,
            progress: Callable[[int, int], None] | None = None,
        ) -> int:
            started.set()
            await asyncio.sleep(60)
            return 1

    service = UploadService(
        writer=_BlockingWriter(),  # type: ignore[arg-type]
        folders=folders,
        storage=_FakeStorage(),  # type: ignore[arg-type]
        reader=_FakeReader(),  # type: ignore[arg-type]
    )

    task = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"data"), "slow.bin", 4, progress_token="cancel-tok"
        )
    )
    await started.wait()
    assert service.cancel("missing") is False
    assert service.cancel("cancel-tok") is True
    with pytest.raises(asyncio.CancelledError):
        await task

    job = service.get_job("cancel-tok")
    assert job is not None and job.status is UploadStatus.CANCELLED
    assert service.remove("missing") is False
    assert service.remove("cancel-tok") is True
    assert service.get_job("cancel-tok") is None


async def test_duplicate_active_progress_token_does_not_overwrite_first_job(
    db: Database,
) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="DupTok")
    await folders.set_upload_channel(folder.id, 91)

    started = asyncio.Event()
    release = asyncio.Event()

    class _GateWriter(_FakeWriter):
        async def upload_file(
            self,
            chat_id: int,
            stream: BinaryIO,
            file_name: str,
            progress: Callable[[int, int], None] | None = None,
        ) -> int:
            if file_name == "first.bin":
                assert progress is not None
                progress(1, 2)
                started.set()
                await release.wait()
            return await super().upload_file(chat_id, stream, file_name)

    service = UploadService(
        writer=_GateWriter(),  # type: ignore[arg-type]
        folders=folders,
        storage=_FakeStorage(),  # type: ignore[arg-type]
        reader=_FakeReader(),  # type: ignore[arg-type]
    )

    t1 = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"a"), "first.bin", 1, progress_token="shared"
        )
    )
    await started.wait()
    assert upload_progress("shared") == (1, 2)
    t2 = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"b"), "second.bin", 1, progress_token="shared"
        )
    )
    deadline = asyncio.get_running_loop().time() + 2.0
    while len(service.list_jobs()) < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert len(service.list_jobs()) == 2
    second_id = next(j.id for j in service.list_jobs() if j.file_name == "second.bin")
    assert service.cancel(second_id) is True
    with pytest.raises(asyncio.CancelledError):
        await t2
    # Cancelling the colliding second job must not clear the first job's live progress.
    assert upload_progress("shared") == (1, 2)
    assert service.cancel("shared") is True  # cancels first job cleanly
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert upload_progress("shared") == (0, 0)
    statuses = {j.file_name: j.status for j in service.list_jobs()}
    assert statuses == {"first.bin": UploadStatus.CANCELLED, "second.bin": UploadStatus.CANCELLED}


async def test_cancel_mount_uploads_cancels_only_mount_jobs(db: Database) -> None:
    folders = FolderService(db=db)
    folder = await folders.create_folder(name="MountCancel")
    await folders.set_upload_channel(folder.id, 92)

    mount_started = asyncio.Event()

    class _BlockMountWriter(_FakeWriter):
        async def upload_file(
            self,
            chat_id: int,
            stream: BinaryIO,
            file_name: str,
            progress: Callable[[int, int], None] | None = None,
        ) -> int:
            if file_name == "drive.bin":
                mount_started.set()
                await asyncio.sleep(60)
            return await super().upload_file(chat_id, stream, file_name)

    service = UploadService(
        writer=_BlockMountWriter(),  # type: ignore[arg-type]
        folders=folders,
        storage=_FakeStorage(),  # type: ignore[arg-type]
        reader=_FakeReader(),  # type: ignore[arg-type]
    )

    t_mount = asyncio.create_task(
        service.upload_to_folder(folder.id, io.BytesIO(b"m"), "drive.bin", 1, source="mount")
    )
    await mount_started.wait()
    t_gui = asyncio.create_task(
        service.upload_to_folder(
            folder.id, io.BytesIO(b"g"), "gui.bin", 1, progress_token="gui-only"
        )
    )
    deadline = asyncio.get_running_loop().time() + 2.0
    while len(service.list_jobs()) < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)

    cancelled = await service.cancel_mount_uploads()
    assert cancelled == 1
    with pytest.raises(asyncio.CancelledError):
        await t_mount
    await t_gui

    statuses = {j.file_name: j.status for j in service.list_jobs()}
    assert statuses == {"drive.bin": UploadStatus.CANCELLED, "gui.bin": UploadStatus.DONE}
