"""Cross-machine structure sync: op-log merge, LWW, tombstones, convergence,
and full push/pull roundtrip over an in-memory fake Telegram transport."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db.models import Base
from corbula.db.repositories import SettingRepo, VirtualFolderRepo
from corbula.db.session import Database
from corbula.services import sync_log
from corbula.services.folder_service import FolderService
from corbula.services.sync_service import (
    DEFAULT_SEGMENT_WARN_THRESHOLD,
    SegmentCount,
    SyncService,
)
from corbula.telegram.readers import SYNC_FILE_PREFIX, SyncSegment, _is_uploaded_file

pytestmark = pytest.mark.asyncio


class _MemDatabase(Database):
    def __init__(self) -> None:
        self._engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            future=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


async def _fresh_db() -> Database:
    db = _MemDatabase()
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return db


async def _enable_sync(db: Database) -> None:
    async with db.session() as session:
        await SettingRepo(session).set(sync_log.ENABLED_KEY, "1")


async def _tree(db: Database) -> list[tuple[str, str | None, str]]:
    """(name, parent_name, sorted-item-keys) per folder, keyed by uid order."""
    async with db.session() as session:
        repo = VirtualFolderRepo(session)
        folders = list(await repo.list_all())
        by_id = {f.id: f for f in folders}
        out = []
        from corbula.db.repositories import FolderItemRepo

        items_repo = FolderItemRepo(session)
        for f in folders:
            parent = by_id[f.parent_id].name if f.parent_id in by_id else None
            items = await items_repo.list_by_folder(f.id)
            keys = ",".join(sorted(f"{i.chat_id}:{i.message_id}" for i in items))
            out.append((f.name, parent, keys))
        return sorted(out)


# --------------------------------------------------------------------------- #
# Fake Telegram (shared Saved Messages between machines).
# --------------------------------------------------------------------------- #


SAVED_MESSAGES_ID = 999


@dataclass
class _Stored:
    chat_id: int
    message_id: int
    file_name: str
    data: bytes


class FakeTelegram:
    """A shared append-only store keyed by chat + matching reader/writer."""

    def __init__(self) -> None:
        self._segments: list[_Stored] = []
        self._next_id = 1

    # writer surface
    async def upload_file(self, chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        data = stream.read()
        msg_id = self._next_id
        self._next_id += 1
        self._segments.append(_Stored(chat_id, msg_id, file_name, data))
        return msg_id

    # reader surface
    async def get_saved_messages(self) -> object:
        return type("D", (), {"chat_id": SAVED_MESSAGES_ID})()

    async def list_sync_segments(
        self, chat_id: int | None = None, min_id: int = 0
    ) -> list[SyncSegment]:
        target = chat_id if chat_id is not None else SAVED_MESSAGES_ID
        return [
            SyncSegment(message_id=s.message_id, file_name=s.file_name)
            for s in self._segments
            if s.chat_id == target
            and s.message_id > min_id
            and s.file_name.startswith(SYNC_FILE_PREFIX)
        ]

    async def count_sync_segments(self, chat_id: int | None = None, stop_at: int = 0) -> int:
        target = chat_id if chat_id is not None else SAVED_MESSAGES_ID
        count = 0
        for s in self._segments:
            if s.chat_id == target and s.file_name.startswith(SYNC_FILE_PREFIX):
                count += 1
                if stop_at and count >= stop_at:
                    break
        return count

    async def download_document_bytes(
        self, message_id: int, chat_id: int | None = None
    ) -> bytes | None:
        for s in self._segments:
            if s.message_id == message_id:
                return s.data
        return None


def _sync_service(db: Database, telegram: FakeTelegram) -> SyncService:
    return SyncService(db=db, reader=telegram, writer=telegram)  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def db_a() -> AsyncIterator[Database]:
    db = await _fresh_db()
    try:
        yield db
    finally:
        await db.dispose()


@pytest_asyncio.fixture
async def db_b() -> AsyncIterator[Database]:
    db = await _fresh_db()
    try:
        yield db
    finally:
        await db.dispose()


# --------------------------------------------------------------------------- #
# Low-level op-log merge.
# --------------------------------------------------------------------------- #


def _upsert(uid: str, name: str, hlc: str, parent_uid: str | None = None) -> dict:
    return {
        "t": sync_log.OP_UPSERT_FOLDER,
        "hlc": hlc,
        "uid": uid,
        "parent_uid": parent_uid,
        "name": name,
        "sort_order": 0,
        "icon": None,
        "color": None,
        "upload_chat_id": None,
    }


async def test_apply_creates_tree(db_a: Database) -> None:
    ops = [
        _upsert("A", "Movies", "0000000001000.000000.dev"),
        _upsert("B", "Action", "0000000001000.000001.dev", parent_uid="A"),
        {
            "t": sync_log.OP_LINK_ITEM,
            "hlc": "0000000001000.000002.dev",
            "folder_uid": "A",
            "chat_id": 5,
            "message_id": 6,
        },
    ]
    async with db_a.session() as session:
        applied = await sync_log.apply_remote_ops(session, ops)
    assert applied == 3
    assert await _tree(db_a) == [("Action", "Movies", ""), ("Movies", None, "5:6")]


async def test_apply_resolves_child_before_parent(db_a: Database) -> None:
    # Child op listed first; the fixpoint loop must still nest it correctly.
    ops = [
        _upsert("B", "Action", "0000000001000.000005.dev", parent_uid="A"),
        _upsert("A", "Movies", "0000000001000.000001.dev"),
    ]
    async with db_a.session() as session:
        await sync_log.apply_remote_ops(session, ops)
    assert await _tree(db_a) == [("Action", "Movies", ""), ("Movies", None, "")]


async def test_upsert_is_last_writer_wins(db_a: Database) -> None:
    async def apply(*ops: dict) -> None:
        async with db_a.session() as session:
            await sync_log.apply_remote_ops(session, list(ops))

    await apply(_upsert("A", "Old", "0000000001000.000000.dev"))
    await apply(_upsert("A", "New", "0000000002000.000000.dev"))  # newer wins
    await apply(_upsert("A", "Stale", "0000000000500.000000.dev"))  # stale ignored
    assert [t[0] for t in await _tree(db_a)] == ["New"]


def _delete(uid: str, hlc: str) -> dict:
    return {"t": sync_log.OP_DELETE_FOLDER, "hlc": hlc, "uid": uid}


async def test_delete_tombstone_blocks_stale_resurrection(db_a: Database) -> None:
    async def apply(*ops: dict) -> None:
        async with db_a.session() as session:
            await sync_log.apply_remote_ops(session, list(ops))

    await apply(_upsert("A", "Movies", "0000000001000.000000.dev"))
    await apply(_delete("A", "0000000002000.000000.dev"))
    await apply(_upsert("A", "Zombie", "0000000001500.000000.dev"))  # older — ignored
    assert await _tree(db_a) == []


async def test_delete_then_newer_upsert_recreates(db_a: Database) -> None:
    async def apply(*ops: dict) -> None:
        async with db_a.session() as session:
            await sync_log.apply_remote_ops(session, list(ops))

    await apply(_upsert("A", "Movies", "0000000001000.000000.dev"))
    await apply(_delete("A", "0000000002000.000000.dev"))
    await apply(_upsert("A", "Reborn", "0000000003000.000000.dev"))  # newer — recreates
    assert [t[0] for t in await _tree(db_a)] == ["Reborn"]


async def test_convergence_regardless_of_order(db_a: Database, db_b: Database) -> None:
    ops = [
        _upsert("A", "Movies", "0000000001000.000000.dev1"),
        _upsert("B", "TV", "0000000001000.000000.dev2"),
        _upsert("A", "Films", "0000000002000.000000.dev1"),  # rename A later
        _upsert("C", "Action", "0000000001500.000000.dev1", parent_uid="A"),
        {
            "t": sync_log.OP_LINK_ITEM,
            "hlc": "0000000001600.000000.dev2",
            "folder_uid": "B",
            "chat_id": 7,
            "message_id": 8,
        },
    ]
    async with db_a.session() as session:
        await sync_log.apply_remote_ops(session, list(ops))
    async with db_b.session() as session:
        await sync_log.apply_remote_ops(session, list(reversed(ops)))
    assert await _tree(db_a) == await _tree(db_b)


# --------------------------------------------------------------------------- #
# Full push / pull roundtrip + epoch override.
# --------------------------------------------------------------------------- #


async def test_push_pull_roundtrip(db_a: Database, db_b: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    fs_a = FolderService(db=db_a)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    root = await fs_a.create_folder("Movies")
    await fs_a.create_folder("Action", parent_id=root.id)
    await fs_a.link_message(root.id, chat_id=11, message_id=22)
    push = await sync_a.push()
    assert push.segment_uploaded and push.pushed_ops == 3

    result = await sync_b.pull()
    assert result.segments == 1
    assert await _tree(db_b) == await _tree(db_a)

    # An edit on B flows back to A.
    folders_b = await FolderService(db=db_b).list_folders()
    movies_b = next(f for f in folders_b if f.name == "Movies")
    await FolderService(db=db_b).rename_folder(movies_b.id, "Cinema")
    await sync_b.push()
    await sync_a.pull()
    assert "Cinema" in [t[0] for t in await _tree(db_a)]


async def test_custom_target_channel_routes_segments(db_a: Database, db_b: Database) -> None:
    telegram = FakeTelegram()
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)
    # A points at channel 555; enabling + setting the target seeds a snapshot there.
    await FolderService(db=db_a).create_folder("Shared")
    # (sync only records ops once enabled, but the snapshot is built from the tree)
    status, needs_snapshot = await sync_a.set_settings(enabled=True, chat_id=555)
    assert status.chat_id == 555 and needs_snapshot
    await sync_a.push_snapshot()
    # Saved Messages (999) stayed empty; channel 555 holds the segment.
    assert await telegram.list_sync_segments(chat_id=SAVED_MESSAGES_ID) == []
    assert len(await telegram.list_sync_segments(chat_id=555)) >= 1
    # B, pointed at the same channel, adopts the tree from there.
    await sync_b.set_settings(enabled=True, chat_id=555)
    await sync_b.pull()
    assert [t[0] for t in await _tree(db_b)] == ["Shared"]


async def test_own_segments_are_not_reapplied(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    fs_a = FolderService(db=db_a)
    sync_a = _sync_service(db_a, telegram)
    await fs_a.create_folder("Movies")
    await sync_a.push()
    # Pulling our own just-pushed segment is a no-op (device-id guard).
    result = await sync_a.pull()
    assert result.applied == 0


async def test_higher_epoch_snapshot_overwrites(db_a: Database, db_b: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    fs_a, fs_b = FolderService(db=db_a), FolderService(db=db_b)
    sync_a, sync_b = _sync_service(db_a, telegram), _sync_service(db_b, telegram)

    # B has its own structure; A imports a brand-new one and bumps the epoch.
    await fs_b.create_folder("Old Stuff")
    await fs_a.create_folder("Imported")
    await sync_a.reset_epoch_and_push()

    await sync_b.pull()
    names = [t[0] for t in await _tree(db_b)]
    assert names == ["Imported"]  # B's old tree was discarded
    async with db_b.session() as session:
        epoch = await SettingRepo(session).get(sync_log.EPOCH_KEY)
    assert epoch == "1"


# --------------------------------------------------------------------------- #
# Segment-count prune nudge.
# --------------------------------------------------------------------------- #


async def _seed_segments(telegram: FakeTelegram, n: int) -> None:
    for i in range(n):
        await telegram.upload_file(
            SAVED_MESSAGES_ID, io.BytesIO(b"{}"), f"{SYNC_FILE_PREFIX}e000001-{i:04x}.json"
        )


async def test_segment_count_skips_scan_when_disabled(db_a: Database) -> None:
    telegram = FakeTelegram()
    result = await _sync_service(db_a, telegram).segment_count()
    assert result == SegmentCount(
        count=0, threshold=DEFAULT_SEGMENT_WARN_THRESHOLD, over=False, chat_id=None
    )


async def test_segment_count_reports_under_and_over_threshold(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)

    await _seed_segments(telegram, DEFAULT_SEGMENT_WARN_THRESHOLD)
    under = await sync_a.segment_count()
    assert under.count == DEFAULT_SEGMENT_WARN_THRESHOLD
    assert under.over is False

    await _seed_segments(telegram, 5)
    over = await sync_a.segment_count()
    assert over.over is True
    assert over.count == DEFAULT_SEGMENT_WARN_THRESHOLD + 1  # bounded by stop_at


async def test_segment_count_honours_custom_threshold(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    await sync_a.set_settings(warn_threshold=10)
    assert (await sync_a.status()).warn_threshold == 10

    await _seed_segments(telegram, 11)
    result = await sync_a.segment_count()
    assert result.threshold == 10
    assert result.over is True
    assert result.count == 11  # stop_at = threshold + 1


async def test_segment_count_threshold_zero_disables_nudge(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    await sync_a.set_settings(warn_threshold=0)
    await _seed_segments(telegram, 50)
    result = await sync_a.segment_count()
    assert result.over is False
    assert result.count == 0  # scan skipped entirely


# --------------------------------------------------------------------------- #
# Listing filter.
# --------------------------------------------------------------------------- #


class _FakeFile:
    def __init__(self, name: str | None) -> None:
        self.name = name


class _FakeMsg:
    def __init__(self, name: str | None) -> None:
        self.file = _FakeFile(name)
        self.media = object()


async def test_sync_artifacts_excluded_from_listing() -> None:
    assert _is_uploaded_file(_FakeMsg("vacation.mp4")) is True
    assert _is_uploaded_file(_FakeMsg(f"{SYNC_FILE_PREFIX}e000001-abcd.json")) is False
