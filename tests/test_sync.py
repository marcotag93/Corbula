"""Cross-machine structure sync: op-log merge, LWW, tombstones, convergence,
and full push/pull roundtrip over an in-memory fake Telegram transport."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db.models import Base
from corbula.db.repositories import SettingRepo, VirtualFolderRepo
from corbula.db.session import Database
from corbula.services import revision, sync_log
from corbula.services.folder_service import FolderService
from corbula.services.sync_crypto import SEGMENT_VERSION_V2, SyncDecryptionError
from corbula.services.sync_service import (
    DEFAULT_SEGMENT_WARN_THRESHOLD,
    KIND_OPS,
    KIND_SNAPSHOT,
    SEGMENT_VERSION,
    SegmentCount,
    SyncEncryptionKeyMissingError,
    SyncService,
)
from corbula.telegram.readers import (
    SYNC_FILE_PREFIX,
    ChatNotAllowedError,
    DocumentTooLargeError,
    SyncSegment,
    TelegramReader,
    _is_uploaded_file,
)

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

    def __init__(self, allowed_chats: set[int] | None = None) -> None:
        self._segments: list[_Stored] = []
        self._next_id = 1
        self._allowed_chats = (
            allowed_chats if allowed_chats is not None else {SAVED_MESSAGES_ID, 555}
        )

    async def is_allowed_chat(self, chat_id: int) -> bool:
        return chat_id in self._allowed_chats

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


class _MemPassphraseStore:
    def __init__(self, initial: str | None = None) -> None:
        self._value = initial

    def load(self) -> str | None:
        return self._value

    def store(self, passphrase: str) -> None:
        cleaned = passphrase.strip()
        if len(cleaned) < 8:
            raise ValueError("Sync passphrase must be at least 8 characters")
        self._value = cleaned

    def clear(self) -> None:
        self._value = None


def _sync_service(
    db: Database,
    telegram: FakeTelegram,
    passphrase_store: _MemPassphraseStore | None = None,
) -> SyncService:
    return SyncService(
        db=db,
        reader=telegram,  # type: ignore[arg-type]
        writer=telegram,  # type: ignore[arg-type]
        passphrase_store=passphrase_store or _MemPassphraseStore(),
    )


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


async def test_set_settings_rejects_disallowed_sync_channel(db_a: Database) -> None:
    telegram = FakeTelegram(allowed_chats={SAVED_MESSAGES_ID, 555})
    sync_a = _sync_service(db_a, telegram)

    with pytest.raises(ChatNotAllowedError):
        await sync_a.set_settings(enabled=True, chat_id=777)

    # Saved Messages (chat_id=0 / None) remains allowed.
    status, _ = await sync_a.set_settings(enabled=True, chat_id=0)
    assert status.chat_id is None

    # Even if a disallowed chat_id were present in DB, push refuses to upload there.
    async with db_a.session() as session:
        await SettingRepo(session).set(sync_log.CHAT_ID_KEY, "777")
    await FolderService(db=db_a).create_folder("Blocked")
    with pytest.raises(ChatNotAllowedError):
        await sync_a.push()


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


# --------------------------------------------------------------------------- #
# CR-016: Cycle prevention & recovery.
# --------------------------------------------------------------------------- #


async def test_concurrent_cyclic_moves_converge_deterministically(
    db_a: Database, db_b: Database
) -> None:
    base = [
        _upsert("A", "A", "0000000001000.000000.dev1"),
        _upsert("B", "B", "0000000001000.000001.dev1"),
    ]
    move_b_under_a = _upsert("B", "B", "0000000002000.000000.dev1", parent_uid="A")
    move_a_under_b = _upsert("A", "A", "0000000003000.000000.dev2", parent_uid="B")

    # Apply in opposite segment arrival orders across two peers.
    for db, seq in (
        (db_a, [base, [move_b_under_a], [move_a_under_b]]),
        (db_b, [base, [move_a_under_b], [move_b_under_a]]),
    ):
        for batch in seq:
            async with db.write_session() as session:
                await sync_log.apply_remote_ops(session, batch)

    tree_a = await _tree(db_a)
    tree_b = await _tree(db_b)
    assert tree_a == tree_b
    # Newer edge (A -> B at t=3000) wins; older edge (B -> A at t=2000) breaks to root.
    assert tree_a == [("A", "B", ""), ("B", None, "")]


async def test_three_node_cycle_converges_across_orders(db_a: Database, db_b: Database) -> None:
    base = [
        _upsert("A", "A", "0000000001000.000000.d1"),
        _upsert("B", "B", "0000000001000.000001.d1"),
        _upsert("C", "C", "0000000001000.000002.d1"),
    ]
    op1 = _upsert("B", "B", "0000000002000.000000.d1", parent_uid="A")
    op2 = _upsert("C", "C", "0000000003000.000000.d2", parent_uid="B")
    op3 = _upsert("A", "A", "0000000004000.000000.d3", parent_uid="C")

    for db, seq in (
        (db_a, [base, [op1], [op2], [op3]]),
        (db_b, [base, [op3], [op2], [op1]]),
    ):
        for batch in seq:
            async with db.write_session() as session:
                await sync_log.apply_remote_ops(session, batch)

    assert await _tree(db_a) == await _tree(db_b)
    assert await _tree(db_a) == [("A", "C", ""), ("B", None, ""), ("C", "B", "")]


async def test_replace_with_snapshot_wipes_corrupted_cyclic_folders(db_a: Database) -> None:
    fs = FolderService(db=db_a)
    a = await fs.create_folder("A")
    b = await fs.create_folder("B", parent_id=a.id)
    async with db_a.write_session() as session:
        await session.execute(
            text("UPDATE virtual_folders SET parent_id = :b WHERE id = :a"),
            {"a": a.id, "b": b.id},
        )

    async with db_a.write_session() as session:
        await sync_log.replace_with_snapshot(
            session, [_upsert("FRESH", "Clean", "0000000005000.000000.dev2")]
        )
    assert await _tree(db_a) == [("Clean", None, "")]


# --------------------------------------------------------------------------- #
# CR-017: Poison-pill segment validation, size cap & transient errors.
# --------------------------------------------------------------------------- #


async def test_pull_discards_poison_pills_and_advances_hwm(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)

    bad_payloads: list[bytes] = [
        b"not json at all",
        json.dumps(
            {"corbula_sync": 99, "epoch": 0, "device_id": "d2", "kind": KIND_OPS, "ops": []}
        ).encode(),
        json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": -1,
                "device_id": "d2",
                "kind": KIND_OPS,
                "ops": [],
            }
        ).encode(),
        json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "d2",
                "kind": "bogus",
                "ops": [],
            }
        ).encode(),
        json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "d2",
                "kind": KIND_OPS,
                "ops": [
                    {"t": sync_log.OP_UPSERT_FOLDER, "hlc": "bad-hlc", "uid": "X", "name": "Bad"}
                ],
            }
        ).encode(),
        json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "d2",
                "kind": KIND_OPS,
                "ops": [
                    {
                        "t": sync_log.OP_UPSERT_FOLDER,
                        "hlc": "0000000001000.000000.d2",
                        "uid": "X",
                        "name": "BadColor",
                        "color": "not-hex",
                    }
                ],
            }
        ).encode(),
        json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "d2",
                "kind": KIND_OPS,
                "ops": [
                    {
                        "t": sync_log.OP_LINK_ITEM,
                        "hlc": "0000000001000.000000.d2",
                        "folder_uid": "X",
                        "chat_id": True,
                        "message_id": 1,
                    }
                ],
            }
        ).encode(),
    ]
    for i, raw in enumerate(bad_payloads):
        await telegram.upload_file(
            SAVED_MESSAGES_ID, io.BytesIO(raw), f"{SYNC_FILE_PREFIX}e000000-bad{i}.json"
        )

    # Also test oversized segment raising DocumentTooLargeError.
    oversized_id = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(b"{}"), f"{SYNC_FILE_PREFIX}e000000-huge.json"
    )
    good_seg = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "d2",
            "kind": KIND_OPS,
            "ops": [_upsert("OK", "Survived", "0000000002000.000000.d2")],
        }
    ).encode()
    good_id = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(good_seg), f"{SYNC_FILE_PREFIX}e000000-good.json"
    )

    orig_download = telegram.download_document_bytes

    async def _download(message_id: int, chat_id: int | None = None) -> bytes | None:
        if message_id == oversized_id:
            raise DocumentTooLargeError("too large")
        return await orig_download(message_id, chat_id=chat_id)

    telegram.download_document_bytes = _download  # type: ignore[method-assign]

    sync_a = _sync_service(db_a, telegram)
    result = await sync_a.pull()
    assert result.applied == 1
    assert result.changed is True
    assert (await sync_a.status()).high_watermark == good_id
    assert [t[0] for t in await _tree(db_a)] == ["Survived"]


async def test_pull_stops_without_advancing_hwm_on_transient_none(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    seg1 = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "d2",
            "kind": KIND_OPS,
            "ops": [_upsert("A", "First", "0000000001000.000000.d2")],
        }
    ).encode()
    seg2 = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "d2",
            "kind": KIND_OPS,
            "ops": [_upsert("B", "Second", "0000000002000.000000.d2")],
        }
    ).encode()
    id1 = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(seg1), f"{SYNC_FILE_PREFIX}e000000-01.json"
    )
    id2 = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(seg2), f"{SYNC_FILE_PREFIX}e000000-02.json"
    )

    fail_second = True
    orig_download = telegram.download_document_bytes

    async def _flaky(message_id: int, chat_id: int | None = None) -> bytes | None:
        if message_id == id2 and fail_second:
            return None
        return await orig_download(message_id, chat_id=chat_id)

    telegram.download_document_bytes = _flaky  # type: ignore[method-assign]

    sync_a = _sync_service(db_a, telegram)
    first_pull = await sync_a.pull()
    assert first_pull.applied == 1
    assert first_pull.segments == 1
    assert (await sync_a.status()).high_watermark == id1

    fail_second = False
    second_pull = await sync_a.pull()
    assert second_pull.applied == 1
    assert (await sync_a.status()).high_watermark == id2
    assert sorted(t[0] for t in await _tree(db_a)) == ["First", "Second"]


async def test_download_document_bytes_enforces_size_cap() -> None:
    class _Gate:
        async def wait(self) -> None:
            return None

        def note(self, _seconds: int) -> None:
            return None

    class _FakeClient:
        def __init__(self, size: int | None, payload: bytes) -> None:
            self._size = size
            self._payload = payload
            self.downloaded = False

        async def get_me(self) -> object:
            return type("Me", (), {"id": 999})()

        async def get_messages(self, *, entity: int, ids: int) -> object:
            file_obj = type("F", (), {"size": self._size})()
            return type("M", (), {"file": file_obj})()

        async def download_media(self, msg: object, *, file: object) -> bytes:
            self.downloaded = True
            return self._payload

    class _Mgr:
        def __init__(self, client: _FakeClient) -> None:
            self._client = client
            self.flood_gate = _Gate()

        async def get(self) -> _FakeClient:
            return self._client

    # Metadata size exceeds cap -> rejected before download_media runs.
    big_meta = _FakeClient(size=1024, payload=b"x" * 1024)
    reader = TelegramReader(manager=_Mgr(big_meta))  # type: ignore[arg-type]
    with pytest.raises(DocumentTooLargeError):
        await reader.download_document_bytes(1, chat_id=999, max_bytes=100)
    assert big_meta.downloaded is False

    # Missing metadata size, but payload exceeds cap -> rejected after download.
    big_body = _FakeClient(size=None, payload=b"x" * 120)
    reader2 = TelegramReader(manager=_Mgr(big_body))  # type: ignore[arg-type]
    with pytest.raises(DocumentTooLargeError):
        await reader2.download_document_bytes(1, chat_id=999, max_bytes=100)
    assert big_body.downloaded is True


# --------------------------------------------------------------------------- #
# CR-018: CRDT convergence, tombstones in snapshots, locks & push triggers.
# --------------------------------------------------------------------------- #


async def test_snapshot_persists_last_hlc_preventing_resurrection(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    # Folder created before sync was enabled -> last_hlc is None initially.
    fs_a = FolderService(db=db_a)
    await fs_a.create_folder("Legacy")
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    assert await sync_a.push_snapshot() is True
    await sync_b.pull()
    assert [t[0] for t in await _tree(db_b)] == ["Legacy"]

    # Peer B deletes "Legacy" (stamping a newer HLC tombstone).
    legacy_b = (await FolderService(db=db_b).list_folders())[0]
    await FolderService(db=db_b).delete_folder(legacy_b.id)
    await sync_b.push()

    # Before A pulls B's delete, A publishes a second compaction snapshot.
    # Because A persisted Legacy's last_hlc during snapshot #1, snapshot #2 must
    # reuse the old stamp and MUST NOT resurrect Legacy on B.
    assert await sync_a.push_snapshot() is True
    await sync_b.pull()
    assert await _tree(db_b) == []


async def test_compaction_snapshot_propagates_tombstones(db_a: Database, db_b: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    fs_a = FolderService(db=db_a)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    keep = await fs_a.create_folder("Keep")
    gone = await fs_a.create_folder("Gone")
    await fs_a.link_message(keep.id, chat_id=1, message_id=10)
    await fs_a.link_message(keep.id, chat_id=1, message_id=20)
    await sync_a.push()
    await sync_b.pull()
    assert sorted(t[0] for t in await _tree(db_b)) == ["Gone", "Keep"]

    # A deletes Gone and unlinks 1:20, pushes compaction snapshot, and old WAL is pruned.
    await fs_a.delete_folder(gone.id)
    await fs_a.unlink_message_by_ref(keep.id, chat_id=1, message_id=20)
    telegram._segments.clear()
    assert await sync_a.push_snapshot() is True

    # B only sees the compaction snapshot — tombstones inside it must still apply.
    await sync_b.pull()
    assert await _tree(db_b) == [("Keep", None, "1:10")]


async def test_delete_parent_promotes_concurrent_child_for_convergence(
    db_a: Database, db_b: Database
) -> None:
    base = [_upsert("P", "Parent", "0000000001000.000000.d1")]
    del_parent = _delete("P", "0000000002000.000000.d1")
    new_child = _upsert("C", "Child", "0000000002500.000000.d2", parent_uid="P")

    for db, seq in (
        (db_a, [base, [del_parent], [new_child]]),
        (db_b, [base, [new_child], [del_parent]]),
    ):
        for batch in seq:
            async with db.write_session() as session:
                await sync_log.apply_remote_ops(session, batch)

    assert await _tree(db_a) == [("Child", None, "")]
    assert await _tree(db_b) == [("Child", None, "")]


async def test_orphan_reparents_when_parent_arrives_later_at_same_hlc(db_a: Database) -> None:
    child_op = _upsert("C", "Child", "0000000002000.000000.d1", parent_uid="P")
    parent_op = _upsert("P", "Parent", "0000000001000.000000.d1")

    # Child arrives in segment 1 alone -> lands at root.
    async with db_a.write_session() as session:
        await sync_log.apply_remote_ops(session, [child_op])
    assert await _tree(db_a) == [("Child", None, "")]

    # Later compaction snapshot brings Parent + Child at the same HLC -> Child re-parents.
    async with db_a.write_session() as session:
        await sync_log.apply_remote_ops(session, [parent_op, child_op])
    assert await _tree(db_a) == [("Child", "Parent", ""), ("Parent", None, "")]


async def test_empty_higher_epoch_snapshot_marks_changed_and_bumps_revision(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    await FolderService(db=db_b).create_folder("Old")
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    await sync_a.reset_epoch_and_push()
    rev_before = revision.current()
    res = await sync_b.pull()
    assert res.applied == 0
    assert res.changed is True
    assert res.epoch == 1
    assert revision.current() > rev_before
    assert await _tree(db_b) == []

    # Pulling again with no segments preserves current epoch instead of returning 0.
    res_idle = await sync_b.pull()
    assert res_idle.segments == 0
    assert res_idle.epoch == 1
    assert res_idle.changed is False


async def test_set_settings_partial_update_preserves_chat_id(db_a: Database) -> None:
    telegram = FakeTelegram()
    sync_a = _sync_service(db_a, telegram)

    st, _ = await sync_a.set_settings(enabled=True, chat_id=555)
    assert st.chat_id == 555

    # Omitting chat_id keeps 555; passing 0 explicitly switches back to Saved Messages.
    st2, needs_snap = await sync_a.set_settings(warn_threshold=25)
    assert st2.chat_id == 555
    assert st2.warn_threshold == 25
    assert needs_snap is False

    st3, needs_snap3 = await sync_a.set_settings(chat_id=0)
    assert st3.chat_id is None
    assert needs_snap3 is True


async def test_import_library_syncs_additively_without_wiping_peers(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    fs_a, fs_b = FolderService(db=db_a), FolderService(db=db_b)
    sync_a, sync_b = _sync_service(db_a, telegram), _sync_service(db_b, telegram)

    await fs_b.create_folder("PeerExisting")
    await sync_b.push()

    src = await fs_a.create_folder("Temp")
    await fs_a.link_message(src.id, chat_id=4, message_id=40)
    export = await fs_a.export_library()
    await fs_a.delete_folder(src.id)
    await sync_a.push()
    await sync_b.pull()

    await fs_a.import_library(export)
    push = await sync_a.push()
    assert push.segment_uploaded is True
    assert push.pushed_ops == 2

    await sync_b.pull()
    assert await _tree(db_b) == [("PeerExisting", None, ""), ("Temp", None, "4:40")]


async def test_reset_epoch_retries_pending_snapshot_on_next_push(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await FolderService(db=db_a).create_folder("ResetTree")
    sync_a = _sync_service(db_a, telegram)

    fail = True
    orig_upload = telegram.upload_file

    async def _flaky_upload(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        if fail:
            raise RuntimeError("offline")
        return await orig_upload(chat_id, stream, file_name)

    telegram.upload_file = _flaky_upload  # type: ignore[method-assign]

    epoch = await sync_a.reset_epoch_and_push()
    assert epoch == 1
    assert await telegram.list_sync_segments() == []

    # Network recovers after another local edit: next push uploads one complete
    # snapshot covering both and clears the already-snapshotted pending ops.
    await FolderService(db=db_a).create_folder("PostReset")
    fail = False
    res = await sync_a.push()
    assert res.segment_uploaded is True
    assert res.pushed_ops == 1
    assert (await sync_a.status()).pending_ops == 0
    segs = await telegram.list_sync_segments()
    assert len(segs) == 1
    assert "-snap-" in segs[0].file_name
    from corbula.services import sync_crypto

    envelope = json.loads((await telegram.download_document_bytes(segs[0].message_id)) or b"{}")
    assert envelope["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_PLAIN
    assert envelope["epoch"] == 1
    payload = sync_crypto.decode_plain_v3(envelope)
    assert payload["kind"] == KIND_SNAPSHOT
    assert {op["name"] for op in payload["ops"]} == {"ResetTree", "PostReset"}


async def test_folder_mutation_triggers_scheduled_push_and_flush(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    fs_a = FolderService(db=db_a, on_sync_op=lambda: sync_a.schedule_push(delay=60.0))

    await fs_a.create_folder("FromMount")
    assert sync_a._push_handle is not None
    await sync_a.flush()
    assert sync_a._push_handle is None
    assert len(await telegram.list_sync_segments()) == 1

    # cancel_scheduled drops pending timers without uploading (used on logout).
    await fs_a.create_folder("CancelledBeforePush")
    assert sync_a._push_handle is not None
    await sync_a.cancel_scheduled()
    assert sync_a._push_handle is None
    assert len(await telegram.list_sync_segments()) == 1

    # Also test short debounce actually firing on the event loop.
    fs_fast = FolderService(db=db_a, on_sync_op=lambda: sync_a.schedule_push(delay=0.01))
    await fs_fast.create_folder("FastPush")
    deadline = asyncio.get_running_loop().time() + 1.0
    while len(await telegram.list_sync_segments()) < 2:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert len(await telegram.list_sync_segments()) == 2


async def test_pull_bumps_revision_even_if_later_segment_raises(db_a: Database) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    seg1 = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "d2",
            "kind": KIND_OPS,
            "ops": [_upsert("A", "Committed", "0000000001000.000000.d2")],
        }
    ).encode()
    seg2 = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "d2",
            "kind": KIND_OPS,
            "ops": [_upsert("B", "Fails", "0000000002000.000000.d2")],
        }
    ).encode()
    id1 = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(seg1), f"{SYNC_FILE_PREFIX}e000000-01.json"
    )
    id2 = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(seg2), f"{SYNC_FILE_PREFIX}e000000-02.json"
    )

    orig_download = telegram.download_document_bytes

    async def _boom_on_second(message_id: int, chat_id: int | None = None) -> bytes | None:
        if message_id == id2:
            raise ConnectionError("network dropped")
        return await orig_download(message_id, chat_id=chat_id)

    telegram.download_document_bytes = _boom_on_second  # type: ignore[method-assign]

    sync_a = _sync_service(db_a, telegram)
    rev_before = revision.current()
    with pytest.raises(ConnectionError):
        await sync_a.pull()
    assert revision.current() > rev_before
    assert (await sync_a.status()).high_watermark == id1
    assert [t[0] for t in await _tree(db_a)] == ["Committed"]


async def test_sync_status_counts_without_json_parsing_and_chunked_ops_cleanup(
    db_a: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corbula.db import repositories
    from corbula.db.repositories import SyncOpRepo, SyncTombstoneRepo

    telegram = FakeTelegram()
    await _enable_sync(db_a)
    fs_a = FolderService(db=db_a)
    root = await fs_a.create_folder("Bulk")
    for mid in range(12):
        await fs_a.link_message(root.id, chat_id=7, message_id=mid)

    # Force small chunk boundaries to verify chunked delete_ids + upsert_many.
    monkeypatch.setattr(repositories, "_IN_CHUNK_SIZE", 3)
    monkeypatch.setattr(SyncTombstoneRepo, "_CHUNK_SIZE", 3)

    removed = await fs_a.clear_folder_contents(root.id)
    assert removed is not None and len(removed) == 12

    # status() uses SQL COUNT(*) rather than parsing queued JSON payloads.
    def _forbid_loads(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("status() must not deserialize sync_ops payloads")

    monkeypatch.setattr(sync_log.json, "loads", _forbid_loads)
    sync_a = _sync_service(db_a, telegram)
    st = await sync_a.status()
    assert st.pending_ops == 25  # 1 folder + 12 links + 12 unlinks
    monkeypatch.undo()

    # Restoring chunked delete_ids works across multiple chunks.
    monkeypatch.setattr(repositories, "_IN_CHUNK_SIZE", 3)
    push = await sync_a.push()
    assert push.segment_uploaded is True
    assert push.pushed_ops == 25
    assert (await sync_a.status()).pending_ops == 0

    async with db_a.session() as session:
        assert await SyncOpRepo(session).count_pending() == 0
        assert len(await SyncTombstoneRepo(session).list_all()) == 12


async def test_sync_worker_defers_while_locked_and_resumes_on_unlock(db_a: Database) -> None:
    from corbula.services.security_service import SecurityService

    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sec = SecurityService(db=db_a)
    await sec.set_passcode("1234", None)
    sec.lock()

    sync_a = SyncService(
        db=db_a,
        reader=telegram,  # type: ignore[arg-type]
        writer=telegram,  # type: ignore[arg-type]
        is_locked=sec.is_locked,
    )
    sec._on_unlock = sync_a.notify_unlocked
    sync_a._worker._debounce = 0.01

    fs_a = FolderService(db=db_a, on_sync_op=lambda: sync_a.schedule_push(delay=0.01))
    await fs_a.create_folder("WhileLocked")
    await asyncio.sleep(0.05)
    assert await telegram.list_sync_segments() == []

    # flush() also respects lock so shutdown never contacts Telegram while locked.
    await sync_a.flush()
    assert await telegram.list_sync_segments() == []

    # Unlocking wakes the deferred worker push.
    assert sync_a._push_handle is None
    assert await sec.verify_passcode("1234") is True
    assert sync_a._push_handle is not None
    sync_a._worker._arm(0.01)
    deadline = asyncio.get_running_loop().time() + 1.0
    while len(await telegram.list_sync_segments()) < 1:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert len(await telegram.list_sync_segments()) == 1


async def test_sync_worker_flood_gate_backoff_coalesce_and_chat_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from corbula.services import sync_worker
    from corbula.services.sync_worker import SyncWorker
    from corbula.telegram.readers import ChatNotAllowedError

    monkeypatch.setattr(sync_worker, "_FLOOD_BUFFER_SECONDS", 0.01)
    flood_left = 0.02
    attempts = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def _push() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("transient")
        if attempts == 2:
            started.set()
            await release.wait()

    async def _enabled() -> bool:
        return True

    worker = SyncWorker(
        push=_push,
        is_enabled=_enabled,
        flood_wait_remaining=lambda: flood_left,
        debounce_seconds=0.01,
        base_retry_seconds=0.01,
        max_retry_seconds=0.02,
        max_retries=3,
    )
    # While flood_left > 0, flush() skips immediately and _run() defers past the gate.
    await worker.flush()
    assert attempts == 0

    worker.schedule(delay=0.005)
    await asyncio.sleep(0.015)
    assert attempts == 0
    flood_left = 0.0

    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert attempts == 2  # deferred past flood gate, failed once, retried via backoff

    # Schedule arriving mid-push sets dirty flag and triggers one follow-up push.
    worker.schedule(delay=0.01)
    release.set()
    deadline = asyncio.get_running_loop().time() + 1.0
    while attempts < 3:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert attempts == 3
    await worker.cancel()

    # ChatNotAllowedError halts retries immediately.
    disallowed_calls = 0

    async def _disallowed_push() -> None:
        nonlocal disallowed_calls
        disallowed_calls += 1
        raise ChatNotAllowedError("forbidden")

    worker2 = SyncWorker(
        push=_disallowed_push,
        is_enabled=_enabled,
        debounce_seconds=0.01,
        base_retry_seconds=0.01,
        max_retries=3,
    )
    worker2.schedule(delay=0.01)
    await asyncio.sleep(0.06)
    assert disallowed_calls == 1
    assert worker2.pending_timer is None
    await worker2.cancel()


async def test_sync_worker_flush_leaves_no_retry_timer_and_respects_disabled_and_retry_cap() -> (
    None
):
    from corbula.services.sync_worker import SyncWorker

    # 1. Flush during a failing in-flight push must not leave a retry timer armed.
    started = asyncio.Event()
    release = asyncio.Event()

    async def _failing_push() -> None:
        started.set()
        await release.wait()
        raise ConnectionError("offline")

    async def _enabled() -> bool:
        return True

    worker = SyncWorker(
        push=_failing_push,
        is_enabled=_enabled,
        debounce_seconds=0.01,
        base_retry_seconds=10.0,
        max_retries=2,
    )
    worker.schedule(delay=0.005)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    flush_task = asyncio.create_task(worker.flush(timeout=1.0))
    await asyncio.sleep(0.01)
    release.set()
    await flush_task
    assert worker.pending_timer is None

    # 2. Retry cap halts further timers after max_retries failures; disabled sync skips push.
    fail_count = 0

    async def _always_fail() -> None:
        nonlocal fail_count
        fail_count += 1
        raise ConnectionError("down")

    capped = SyncWorker(
        push=_always_fail,
        is_enabled=_enabled,
        debounce_seconds=0.005,
        base_retry_seconds=0.005,
        max_retries=1,
    )
    capped.schedule(delay=0.005)
    await asyncio.sleep(0.06)
    assert fail_count == 2  # initial attempt + 1 retry
    assert capped.pending_timer is None
    await capped.cancel()

    disabled_calls = 0

    async def _never_called() -> None:
        nonlocal disabled_calls
        disabled_calls += 1

    async def _disabled() -> bool:
        return False

    off = SyncWorker(push=_never_called, is_enabled=_disabled, debounce_seconds=0.005)
    off.schedule(delay=0.005)
    await asyncio.sleep(0.03)
    assert disabled_calls == 0


async def test_build_snapshot_ops_avoids_n_plus_one_and_double_updates(db_a: Database) -> None:
    from sqlalchemy import event

    fs = FolderService(db=db_a)
    for i in range(10):
        f = await fs.create_folder(f"Snap-{i}")
        await fs.link_message(f.id, chat_id=9, message_id=i)

    statements: list[str] = []

    def _on_stmt(
        _conn: object,
        _cursor: object,
        statement: str,
        _params: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(db_a.engine.sync_engine, "before_cursor_execute", _on_stmt)
    try:
        async with db_a.write_session() as session:
            ops = await sync_log.build_snapshot_ops(session)
    finally:
        event.remove(db_a.engine.sync_engine, "before_cursor_execute", _on_stmt)
    assert len(ops) == 20
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    updates = [s for s in statements if s.lstrip().upper().startswith("UPDATE")]
    assert len(selects) <= 6
    assert len(updates) <= 3


async def test_reorder_restore_and_import_avoid_redundant_folder_updates(db_a: Database) -> None:
    from sqlalchemy import event

    await _enable_sync(db_a)
    fs = FolderService(db=db_a)
    parent = await fs.create_folder("Parent")
    kids = [await fs.create_folder(f"K-{i}", parent_id=parent.id) for i in range(6)]
    for i, kid in enumerate(kids):
        await fs.link_message(kid.id, chat_id=5, message_id=i)

    statements: list[tuple[str, int]] = []

    def _on_stmt(
        _conn: object,
        _cursor: object,
        statement: str,
        params: object,
        _context: object,
        executemany: bool,
    ) -> None:
        rows = len(params) if executemany and isinstance(params, list | tuple) else 1
        statements.append((statement, rows))

    event.listen(db_a.engine.sync_engine, "before_cursor_execute", _on_stmt)
    try:
        statements.clear()
        assert await fs.reorder_folders(parent.id, [k.id for k in reversed(kids)]) is True
        folder_updates = [
            (s, rows)
            for s, rows in statements
            if s.lstrip().upper().startswith("UPDATE VIRTUAL_FOLDERS")
        ]
        # Each folder row is updated once with both sort_order and last_hlc (no two-pass flush).
        assert sum(rows for _, rows in folder_updates) == len(kids)
        assert all("last_hlc" in s for s, _ in folder_updates)

        snap = await fs.snapshot_folder(parent.id)
        assert snap is not None
        exported = await fs.export_library()
        await fs.delete_folder(parent.id)

        statements.clear()
        restored = await fs.restore_folder(snap)
        assert restored is not None
        restore_updates = [
            s for s, _ in statements if s.lstrip().upper().startswith("UPDATE VIRTUAL_FOLDERS")
        ]
        assert restore_updates == []

        statements.clear()
        folders_n, items_n = await fs.import_library(exported)
        assert folders_n == 7 and items_n == 6
        import_updates = [
            s for s, _ in statements if s.lstrip().upper().startswith("UPDATE VIRTUAL_FOLDERS")
        ]
        assert import_updates == []
    finally:
        event.remove(db_a.engine.sync_engine, "before_cursor_execute", _on_stmt)


async def test_sync_worker_flush_cancellation_flood_schedule_and_disable_cancel(
    db_a: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from corbula.services import sync_worker
    from corbula.services.sync_worker import SyncWorker

    # 1. Cancelling flush() cancels the in-flight task and re-raises without calling push again.
    started = asyncio.Event()
    calls = 0

    async def _slow_push() -> None:
        nonlocal calls
        calls += 1
        started.set()
        await asyncio.sleep(10.0)

    async def _enabled() -> bool:
        return True

    worker = SyncWorker(push=_slow_push, is_enabled=_enabled, debounce_seconds=0.005)
    worker.schedule(delay=0.005)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    flush_task = asyncio.create_task(worker.flush(timeout=5.0))
    await asyncio.sleep(0.01)
    flush_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await flush_task
    assert calls == 1
    assert worker.pending_timer is None

    # 2. schedule() respects an active FloodGate window instead of shortening the timer.
    monkeypatch.setattr(sync_worker, "_FLOOD_BUFFER_SECONDS", 0.05)
    flood_calls = 0

    async def _flood_push() -> None:
        nonlocal flood_calls
        flood_calls += 1

    flood_worker = SyncWorker(
        push=_flood_push,
        is_enabled=_enabled,
        flood_wait_remaining=lambda: 0.2,
        debounce_seconds=0.01,
    )
    flood_worker.schedule(delay=0.01)
    await asyncio.sleep(0.05)
    assert flood_calls == 0
    assert flood_worker.pending_timer is not None
    await flood_worker.cancel()

    # 3. Disabling sync via set_settings cancels any pending background timer.
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    sync_a.schedule_push(delay=60.0)
    assert sync_a._push_handle is not None
    st, _ = await sync_a.set_settings(enabled=False)
    assert st.enabled is False
    assert sync_a._push_handle is None


# --------------------------------------------------------------------------- #
# F-04: End-to-end encrypted sync (corbula_sync: 2) & Safe Prune Assistant.
# --------------------------------------------------------------------------- #


async def test_encrypted_sync_v2_roundtrip_wrong_key_and_poison_pill(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram, store_a)
    sync_b = _sync_service(db_b, telegram, store_b)

    st_a = await sync_a.set_encryption("correct-horse-battery")
    assert st_a.encrypted is True and st_a.has_passphrase is True

    fs_a = FolderService(db=db_a)
    secret_dir = await fs_a.create_folder("Private Tax 2026")
    await fs_a.link_message(secret_dir.id, chat_id=10, message_id=20)
    push = await sync_a.push()
    assert push.segment_uploaded is True and push.pushed_ops == 2

    # Wire segment must be v2 AEAD with no plaintext folder names.
    assert len(telegram._segments) == 1
    wire_bytes = telegram._segments[0].data
    wire_obj = json.loads(wire_bytes.decode("utf-8"))
    assert wire_obj["corbula_sync"] == SEGMENT_VERSION_V2
    assert b"Private Tax 2026" not in wire_bytes

    # Device B without passphrase fails decryption WITHOUT advancing HWM.
    with pytest.raises(SyncDecryptionError):
        await sync_b.pull()
    assert (await sync_b.status()).high_watermark == 0

    # Device B with wrong passphrase also fails WITHOUT advancing HWM.
    await sync_b.set_encryption("wrong-passphrase-123")
    with pytest.raises(SyncDecryptionError):
        await sync_b.pull()
    assert (await sync_b.status()).high_watermark == 0

    # Entering the right passphrase replays and merges the previously blocked segment.
    await sync_b.set_encryption("correct-horse-battery")
    pull_b = await sync_b.pull()
    assert pull_b.applied == 2 and pull_b.changed is True
    assert await _tree(db_b) == [("Private Tax 2026", None, "10:20")]

    # Structurally malformed v2 envelope (poison-pill) is discarded and advances HWM.
    bad_env = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION_V2,
            "epoch": 0,
            "device_id": "other-dev",
            "kdf": "scrypt",
            "kdf_params": {"n": 1 << 24, "r": 8, "p": 1},
            "salt": "AA==",
            "nonce": "AA==",
            "ct": "AA==",
        }
    ).encode("utf-8")
    bad_id = await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(bad_env), f"{SYNC_FILE_PREFIX}e000000-bad.json"
    )
    pull_poison = await sync_b.pull()
    assert pull_poison.segments == 1 and pull_poison.applied == 0
    assert (await sync_b.status()).high_watermark == bad_id

    # Disabling encryption reverts new pushes to v1 plaintext while keeping existing tree.
    # Encrypted peers reject plaintext downgrades until encryption is disabled locally too.
    st_off = await sync_a.disable_encryption()
    assert st_off.encrypted is False and st_off.has_passphrase is False
    await fs_a.create_folder("Plain Downgrade Blocked")
    await sync_a.push()
    latest_wire = json.loads(telegram._segments[-1].data.decode("utf-8"))
    assert latest_wire["corbula_sync"] == SEGMENT_VERSION
    await sync_b.pull()
    assert ("Plain Downgrade Blocked", None, "") not in await _tree(db_b)

    await sync_b.disable_encryption()
    await fs_a.create_folder("Plain Folder")
    await sync_a.push()
    await sync_b.pull()
    assert ("Plain Folder", None, "") in await _tree(db_b)


async def test_encrypted_sync_fails_closed_when_passphrase_missing_from_keyring(
    db_a: Database,
) -> None:
    telegram = FakeTelegram()
    store_a = _MemPassphraseStore()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram, store_a)
    await sync_a.set_encryption("strong-sync-pass")
    await FolderService(db=db_a).create_folder("Secret")

    # Simulate logout / missing keyring entry while sync_encrypted="1" stays in DB.
    sync_a.clear_secrets()
    st = await sync_a.status()
    assert st.encrypted is True and st.has_passphrase is False

    with pytest.raises(SyncEncryptionKeyMissingError):
        await sync_a.push()
    with pytest.raises(SyncEncryptionKeyMissingError):
        await sync_a.push_snapshot()
    with pytest.raises(SyncEncryptionKeyMissingError):
        await sync_a.reset_epoch_and_push()
    with pytest.raises(SyncEncryptionKeyMissingError):
        await sync_a.prepare_prune_plan()
    assert telegram._segments == []  # zero plaintext leakage

    # Background SyncWorker halts cleanly instead of retrying on missing sync key.
    from corbula.services.sync_worker import SyncWorker

    attempts = 0

    async def _push_missing_key() -> None:
        nonlocal attempts
        attempts += 1
        await sync_a.push()

    worker = SyncWorker(
        push=_push_missing_key,
        is_enabled=sync_a.is_enabled,
        debounce_seconds=0.005,
        base_retry_seconds=0.01,
    )
    worker.schedule(delay=0.005)
    await asyncio.sleep(0.05)
    assert attempts == 1
    assert worker.pending_timer is None
    await worker.cancel()


async def test_safe_prune_plan_creates_checkpoint_with_tombstones_and_preserves_convergence(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram, store_a)
    sync_b = _sync_service(db_b, telegram, store_b)

    # Both machines start synced with two folders, then A deletes one across multiple ops.
    await sync_a.set_encryption("shared-prune-pass")
    await sync_b.set_encryption("shared-prune-pass")
    fs_a = FolderService(db=db_a)
    keep_dir = await fs_a.create_folder("Keep")
    drop_dir = await fs_a.create_folder("Temporary")
    await sync_a.push()
    await sync_b.pull()
    assert [t[0] for t in await _tree(db_b)] == ["Keep", "Temporary"]

    # Device A modifies Keep, deletes Temporary, and leaves one pending op unpushed.
    await fs_a.link_message(keep_dir.id, chat_id=10, message_id=99)
    await sync_a.push()
    await fs_a.delete_folder(drop_dir.id)
    await fs_a.rename_folder(keep_dir.id, "Kept")  # stays pending until prune plan

    plan = await sync_a.prepare_prune_plan()
    assert plan.encrypted is True
    assert plan.prunable_count == 2
    assert plan.total_segments == 3
    assert all(s.message_id < plan.checkpoint.message_id for s in plan.prunable)
    assert (await sync_a.status()).pending_ops == 0
    # Append-only invariant: prepare_prune_plan never deletes anything on Telegram itself.
    assert len(telegram._segments) == 3

    # Simulate user manually deleting ONLY the prunable messages in Telegram.
    prunable_ids = {s.message_id for s in plan.prunable}
    telegram._segments = [s for s in telegram._segments if s.message_id not in prunable_ids]
    assert [s.message_id for s in telegram._segments] == [plan.checkpoint.message_id]

    # Device B (which still had "Temporary") pulls ONLY the checkpoint and converges cleanly.
    await sync_b.pull()
    assert await _tree(db_b) == [("Kept", None, "10:99")]

    # Disabled sync rejects prune plan cleanly.
    await sync_a.set_settings(enabled=False)
    with pytest.raises(ValueError, match="disabled"):
        await sync_a.prepare_prune_plan()


async def test_forgotten_passphrase_recovery_via_reset_epoch(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto

    telegram = FakeTelegram()
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram, store_a)
    sync_b = _sync_service(db_b, telegram, store_b)

    # Epoch 0: A pushes encrypted segment with OLD (later forgotten) passphrase.
    await sync_a.set_encryption("old-forgotten-pass")
    fs_a = FolderService(db=db_a)
    await fs_a.create_folder("Old")
    await sync_a.push()

    # A switches to NEW passphrase, adds a folder, resets epoch -> epoch 1 snapshot, then pushes op.
    await sync_a.set_encryption("new-recovery-pass")
    await fs_a.create_folder("Recovered")
    epoch = await sync_a.reset_epoch_and_push()
    assert epoch == 1
    await fs_a.create_folder("AfterReset")
    await sync_a.push()

    # Fresh device B configured with wrong key STILL fails decryption without advancing HWM.
    await sync_b.set_encryption("still-wrong-pass")
    with pytest.raises(SyncDecryptionError):
        await sync_b.pull()
    assert (await sync_b.status()).high_watermark == 0

    # A forged plaintext v1 higher-epoch snapshot must NOT bypass encrypted mode on B.
    forged_v1 = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 99,
            "device_id": "attacker",
            "kind": KIND_SNAPSHOT,
            "ops": [_upsert("X", "Evil", "0000000009999.000000.attacker")],
        }
    ).encode("utf-8")
    await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(forged_v1), f"{SYNC_FILE_PREFIX}e000099-evil.json"
    )
    with pytest.raises(SyncDecryptionError):
        await sync_b.pull()
    assert (await sync_b.status()).high_watermark == 0
    telegram._segments.pop()

    # Device B configured with NEW passphrase jumps over undecryptable epoch 0 to epoch 1 snapshot.
    await sync_b.set_encryption("new-recovery-pass")
    res_b = await sync_b.pull()
    assert res_b.epoch == 1 and res_b.changed is True
    assert [t[0] for t in await _tree(db_b)] == ["AfterReset", "Old", "Recovered"]

    # An out-of-order stale epoch 0 segment encrypted with old key is skipped without error.
    stale_env = sync_crypto.encrypt_segment(
        epoch=0,
        device_id="stale-peer",
        body={
            "kind": KIND_OPS,
            "ops": [_upsert("S", "StaleEpoch0", "0000000009999.000000.stale")],
        },
        passphrase="old-forgotten-pass",
        salt=sync_crypto.generate_salt(),
    )
    await telegram.upload_file(
        SAVED_MESSAGES_ID,
        io.BytesIO(json.dumps(stale_env).encode("utf-8")),
        f"{SYNC_FILE_PREFIX}e000000-stale.json",
    )
    res_after = await sync_b.pull()
    assert res_after.applied == 0 and res_after.epoch == 1
    assert "StaleEpoch0" not in [t[0] for t in await _tree(db_b)]


async def test_prepare_prune_plan_excludes_concurrent_peer_segment_and_preserves_hwm(
    db_a: Database, db_b: Database
) -> None:
    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    await FolderService(db=db_a).create_folder("Base")
    await sync_a.push()
    await sync_b.pull()
    await FolderService(db=db_b).create_folder("ConcurrentPeer")
    peer_injected = False
    orig_push_snap = sync_a._push_snapshot_segment_locked

    async def _push_snap_with_race(*, chat_id: int | None = None) -> tuple[int, str] | None:
        nonlocal peer_injected
        if not peer_injected:
            peer_injected = True
            # Peer B uploads between A's _pull_locked() and A's checkpoint upload.
            await sync_b.push()
        return await orig_push_snap(chat_id=chat_id)

    sync_a._push_snapshot_segment_locked = _push_snap_with_race  # type: ignore[method-assign]
    plan = await sync_a.prepare_prune_plan()

    peer_seg_id = telegram._segments[1].message_id
    assert peer_seg_id < plan.checkpoint.message_id
    assert peer_seg_id not in {s.message_id for s in plan.prunable}
    # HWM stayed below the concurrent peer segment so the next pull merges it cleanly.
    assert (await sync_a.status()).high_watermark < peer_seg_id
    await sync_a.pull()
    assert [t[0] for t in await _tree(db_a)] == ["Base", "ConcurrentPeer"]


async def test_reset_epoch_rejects_disallowed_channel_without_bumping_epoch(
    db_a: Database,
) -> None:
    telegram = FakeTelegram(allowed_chats={SAVED_MESSAGES_ID})
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    await FolderService(db=db_a).create_folder("Local")
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.CHAT_ID_KEY, "777")

    with pytest.raises(ChatNotAllowedError):
        await sync_a.reset_epoch_and_push()

    st = await sync_a.status()
    assert st.epoch == 0
    assert st.pending_ops == 1


async def test_channel_preferences_sync_roundtrip_snapshot_and_validation(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.settings_service import SettingsService

    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)
    settings_a = SettingsService(db=db_a)
    settings_b = SettingsService(db=db_b)

    await settings_a.set_channel_color(-1001, "#41d3da")
    await settings_a.set_channel_hidden(-1002, True)
    await settings_a.set_channel_order([-1001, -1003, -1002])
    push_res = await sync_a.push()
    assert push_res.pushed_ops == 3 and push_res.segment_uploaded is True

    pull_res = await sync_b.pull()
    assert pull_res.changed is True and pull_res.applied == 3
    assert await settings_b.get_channel_colors() == {"-1001": "#41d3da"}
    assert await settings_b.get_hidden_channels() == [-1002]
    assert await settings_b.get_channel_order() == [-1001, -1003, -1002]

    # Unhiding all channels propagates and survives compaction snapshots.
    await settings_a.show_all_channels()
    assert await sync_a.push_snapshot() is True
    db_c = await _fresh_db()
    try:
        await _enable_sync(db_c)
        sync_c = _sync_service(db_c, telegram)
        await sync_c.pull()
        settings_c = SettingsService(db=db_c)
        assert await settings_c.get_channel_colors() == {"-1001": "#41d3da"}
        assert await settings_c.get_hidden_channels() == []
        assert await settings_c.get_channel_order() == [-1001, -1003, -1002]
    finally:
        await db_c.dispose()

    # Machine B pulls the snapshot first so hidden_channels clears there too.
    await sync_b.pull()
    assert await settings_b.get_hidden_channels() == []

    # Poison-pill setting op (non-allowlisted key or bad color) is discarded cleanly.
    bad_seg = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "attacker",
            "kind": KIND_OPS,
            "ops": [
                {
                    "t": sync_log.OP_UPSERT_SETTING,
                    "hlc": "0000000009999.000000.attacker",
                    "key": "downloads_dir",
                    "value": ["/etc"],
                }
            ],
        }
    ).encode("utf-8")
    await telegram.upload_file(
        SAVED_MESSAGES_ID, io.BytesIO(bad_seg), f"{SYNC_FILE_PREFIX}e000000-badset.json"
    )
    res_bad = await sync_b.pull()
    assert res_bad.applied == 0 and res_bad.segments == 1


async def test_sync_status_reports_last_error_and_clears_on_recovery(db_a: Database) -> None:
    class _FlakyTelegram(FakeTelegram):
        fail_next = True

        async def upload_file(self, chat_id: int, stream: io.BytesIO, file_name: str) -> int:
            if self.fail_next:
                raise RuntimeError("network offline")
            return await super().upload_file(chat_id, stream, file_name)

    telegram = _FlakyTelegram()
    await _enable_sync(db_a)
    sync_a = _sync_service(db_a, telegram)
    await FolderService(db=db_a).create_folder("Work")

    with pytest.raises(RuntimeError, match="network offline"):
        await sync_a.push()
    st_err = await sync_a.status()
    assert st_err.last_error == "network offline"
    assert st_err.pending_ops == 1

    telegram.fail_next = False
    await sync_a.push()
    st_ok = await sync_a.status()
    assert st_ok.last_error is None
    assert st_ok.pending_ops == 0


async def test_tags_and_smart_views_sync_roundtrip_tombstones_and_epoch_reset(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.tag_service import TagService

    telegram = FakeTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)
    tags_a = TagService(db=db_a)
    tags_b = TagService(db=db_b)

    await tags_a.add_tags([(10, 1), (10, 2)], ["4k", "favorite"])
    sv = await tags_a.create_smart_view(
        name="4K Favs", query="dune", kind="video", min_size=1024, tags=["4k", "favorite"]
    )
    await sync_a.push()

    res = await sync_b.pull()
    assert res.changed is True and res.applied == 5
    assert (await tags_b.tags_map()) == {
        (10, 1): ["4k", "favorite"],
        (10, 2): ["4k", "favorite"],
    }
    views_b = await tags_b.list_smart_views()
    assert len(views_b) == 1 and views_b[0].name == "4K Favs"
    assert views_b[0].tags == ["4k", "favorite"]

    # Tag removal + smart-view delete propagate via tombstones & compaction snapshots.
    await tags_a.remove_tags([(10, 2)], ["favorite"])
    await tags_a.delete_smart_view(sv.id)
    await sync_a.push_snapshot()

    await sync_b.pull()
    assert (await tags_b.tags_map()) == {(10, 1): ["4k", "favorite"], (10, 2): ["4k"]}
    assert await tags_b.list_smart_views() == []

    # Higher-epoch snapshot replaces local tags and smart views cleanly.
    await tags_b.add_tags([(99, 99)], ["local-only"])
    await sync_a.reset_epoch_and_push()
    res_epoch = await sync_b.pull()
    assert res_epoch.epoch == 1 and res_epoch.changed is True
    assert (99, 99) not in await tags_b.tags_map()


async def test_f05_f06_review_error_clearing_snapshot_sanitization_and_validation(
    db_a: Database, db_b: Database
) -> None:
    from corbula.db.models import SmartView
    from corbula.services.tag_service import TagService

    class _FlakyTelegram(FakeTelegram):
        fail_upload = False

        async def upload_file(self, chat_id: int, stream: io.BytesIO, file_name: str) -> int:
            if self.fail_upload:
                raise RuntimeError("snapshot offline")
            return await super().upload_file(chat_id, stream, file_name)

    telegram = _FlakyTelegram()
    await _enable_sync(db_a)
    await _enable_sync(db_b)
    sync_a = _sync_service(db_a, telegram)
    sync_b = _sync_service(db_b, telegram)

    # 1. push_snapshot records failure error and clears both service & worker errors on success.
    telegram.fail_upload = True
    with pytest.raises(RuntimeError, match="snapshot offline"):
        await sync_a.push_snapshot()
    assert (await sync_a.status()).last_error == "snapshot offline"
    sync_a._worker._last_error = "stale worker error"
    telegram.fail_upload = False
    assert await sync_a.push_snapshot() is True
    assert (await sync_a.status()).last_error is None

    # 2. prepare_prune_plan clears stale errors on success; cancel_scheduled(clear_error=False)
    # preserves an existing decryption/pull error.
    sync_a._last_error = "wrong passphrase"
    await sync_a.cancel_scheduled(clear_error=False)
    assert (await sync_a.status()).last_error == "wrong passphrase"
    sync_a._worker._last_error = "old worker error"
    await sync_a.prepare_prune_plan()
    assert (await sync_a.status()).last_error is None

    # 3. Corrupt local setting/smart-view DB values are sanitized before snapshot upload so
    # peers still validate and apply the snapshot cleanly.
    async with db_a.write_session() as session:
        settings = SettingRepo(session)
        await settings.set("channel_colors", json.dumps({"-1001": "#41D3DA", "-1002": "not-hex"}))
        await settings.set("hidden_channels", json.dumps([-1001, True]))
        session.add(
            SmartView(
                name="Clean View",
                query="",
                tags_json=json.dumps(["#cafe\u0301", "bad/tag!"]),
                color="invalid",
            )
        )
    assert await sync_a.push_snapshot() is True
    res_b = await sync_b.pull()
    assert res_b.changed is True
    views_b = await TagService(db=db_b).list_smart_views()
    assert len(views_b) == 1
    assert views_b[0].tags == ["caf\u00e9"]
    assert views_b[0].color is None

    # 4. Remote smart-view poison pills (whitespace-only name or min_size > max_size) are rejected.
    for bad_op in (
        {
            "t": sync_log.OP_UPSERT_SMART_VIEW,
            "hlc": "0000000009998.000000.attacker",
            "uid": "sv-blank",
            "name": "   ",
            "tags": [],
        },
        {
            "t": sync_log.OP_UPSERT_SMART_VIEW,
            "hlc": "0000000009999.000000.attacker",
            "uid": "sv-invert",
            "name": "Inverted",
            "min_size": 500,
            "max_size": 100,
            "tags": [],
        },
    ):
        seg = json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "attacker",
                "kind": KIND_OPS,
                "ops": [bad_op],
            }
        ).encode("utf-8")
        await telegram.upload_file(
            SAVED_MESSAGES_ID, io.BytesIO(seg), f"{SYNC_FILE_PREFIX}e000000-badsv.json"
        )
    res_poison = await sync_b.pull()
    assert res_poison.applied == 0 and res_poison.segments == 2
    assert len(await TagService(db=db_b).list_smart_views()) == 1


async def test_reader_list_sync_segments_populates_utc_date() -> None:
    from datetime import UTC, datetime, timedelta, timezone
    from types import SimpleNamespace

    from corbula.telegram.client import FloodGate

    tz_plus2 = timezone(timedelta(hours=2))
    msgs = [
        SimpleNamespace(
            id=10,
            date=datetime(2026, 4, 1, 14, 30, tzinfo=tz_plus2),
            file=SimpleNamespace(name=f"{SYNC_FILE_PREFIX}e000001-00000001.json"),
        ),
        SimpleNamespace(
            id=11,
            date=datetime(2026, 4, 1, 13, 0),  # naive datetime
            file=SimpleNamespace(name=f"{SYNC_FILE_PREFIX}e000001-00000002.json"),
        ),
        SimpleNamespace(
            id=12,
            date=None,
            file=SimpleNamespace(name=f"{SYNC_FILE_PREFIX}e000001-00000003.json"),
        ),
        SimpleNamespace(
            id=13,
            date=datetime(2026, 4, 1, 13, 5, tzinfo=UTC),
            file=SimpleNamespace(name="photo.jpg"),
        ),
    ]

    class _Client:
        def iter_messages(self, **kwargs: object) -> AsyncIterator[object]:
            async def _gen() -> AsyncIterator[object]:
                for m in msgs:
                    yield m

            return _gen()

    class _Mgr:
        flood_gate = FloodGate()

        async def get(self) -> _Client:
            return _Client()

    reader = TelegramReader(manager=_Mgr())  # type: ignore[arg-type]
    segments = await reader.list_sync_segments(chat_id=-1001234)

    assert segments == [
        SyncSegment(
            message_id=10,
            file_name=f"{SYNC_FILE_PREFIX}e000001-00000001.json",
            date=datetime(2026, 4, 1, 12, 30, tzinfo=UTC),
        ),
        SyncSegment(
            message_id=11,
            file_name=f"{SYNC_FILE_PREFIX}e000001-00000002.json",
            date=datetime(2026, 4, 1, 13, 0, tzinfo=UTC),
        ),
        SyncSegment(
            message_id=12,
            file_name=f"{SYNC_FILE_PREFIX}e000001-00000003.json",
            date=None,
        ),
    ]


def _make_fake_dialog(
    chat_id: int,
    title: str,
    *,
    is_channel: bool = True,
    is_group: bool = False,
    is_user: bool = False,
    is_self: bool = False,
    creator: bool = True,
    username: str | None = None,
    usernames: list[object] | None = None,
    broadcast: bool | None = None,
    left: bool = False,
) -> object:
    from types import SimpleNamespace

    entity_fields: dict[str, object] = {
        "creator": creator,
        "username": username,
        "is_self": is_self,
        "left": left,
    }
    if usernames is not None:
        entity_fields["usernames"] = usernames
    if broadcast is not None:
        entity_fields["broadcast"] = broadcast
    return SimpleNamespace(
        id=chat_id,
        name=title,
        is_channel=is_channel,
        is_group=is_group,
        is_user=is_user,
        unread_count=0,
        entity=SimpleNamespace(**entity_fields),
    )


class _DialogSyncClient:
    def __init__(
        self,
        dialogs: list[object],
        abouts: dict[int, str | None],
        segments_by_chat: dict[int, list[str]] | None = None,
        full_error: Exception | None = None,
    ) -> None:
        self.dialogs = dialogs
        self.abouts = abouts
        self.segments_by_chat = segments_by_chat or {}
        self.full_error = full_error
        self.full_calls: list[int] = []
        self.dialog_scans = 0
        self.msg_scans: list[int] = []

    def iter_dialogs(self, limit: int = 200) -> AsyncIterator[object]:
        self.dialog_scans += 1
        items = list(self.dialogs)

        async def _gen() -> AsyncIterator[object]:
            for d in items:
                yield d

        return _gen()

    async def __call__(self, request: object) -> object:
        from types import SimpleNamespace

        channel_id = int(request.channel)  # type: ignore[attr-defined]
        self.full_calls.append(channel_id)
        if self.full_error is not None:
            raise self.full_error
        return SimpleNamespace(full_chat=SimpleNamespace(about=self.abouts.get(channel_id)))

    def iter_messages(self, *, entity: int, **kwargs: object) -> AsyncIterator[object]:
        from types import SimpleNamespace

        self.msg_scans.append(entity)
        names = list(self.segments_by_chat.get(entity, ()))

        async def _gen() -> AsyncIterator[object]:
            for idx, name in enumerate(names, start=1):
                yield SimpleNamespace(id=idx, file=SimpleNamespace(name=name))

        return _gen()


class _DialogSyncMgr:
    def __init__(self, client: _DialogSyncClient) -> None:
        from corbula.telegram.client import FloodGate

        self._client = client
        self.flood_gate = FloodGate()

    async def get(self) -> _DialogSyncClient:
        return self._client


async def test_reader_find_managed_sync_channel() -> None:
    from types import SimpleNamespace

    from telethon.errors import FloodWaitError

    from corbula.telegram.readers import SYNC_CHANNEL_ABOUT, SYNC_CHANNEL_TITLE

    # 1. Public (including active collectible username), supergroup, non-broadcast Channel
    #    (e.g. monoforum), left, non-creator, and differently titled channels are skipped (0 RPCs).
    c_none = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-1001, SYNC_CHANNEL_TITLE, username="public_sync"),
            _make_fake_dialog(
                -10011,
                SYNC_CHANNEL_TITLE,
                usernames=[SimpleNamespace(username="collectible", active=True)],
            ),
            _make_fake_dialog(-1002, SYNC_CHANNEL_TITLE, is_group=True),
            _make_fake_dialog(-10021, SYNC_CHANNEL_TITLE, broadcast=False),
            _make_fake_dialog(-10022, SYNC_CHANNEL_TITLE, left=True),
            _make_fake_dialog(-1003, SYNC_CHANNEL_TITLE, creator=False),
            _make_fake_dialog(-1004, "Other Channel"),
            _make_fake_dialog(
                999, SYNC_CHANNEL_TITLE, is_channel=False, is_user=True, is_self=True
            ),
        ],
        abouts={},
    )
    r_none = TelegramReader(manager=_DialogSyncMgr(c_none))  # type: ignore[arg-type]
    assert await r_none.find_managed_sync_channel() is None
    assert c_none.full_calls == []

    # 2. Homonymous private channel without marker returns None; marked match succeeds
    #    (including channels with an inactive collectible username).
    c_nomarker = _DialogSyncClient(
        dialogs=[_make_fake_dialog(-10010, SYNC_CHANNEL_TITLE)],
        abouts={-10010: "Personal notes"},
    )
    r_nomarker = TelegramReader(manager=_DialogSyncMgr(c_nomarker))  # type: ignore[arg-type]
    assert await r_nomarker.find_managed_sync_channel() is None
    assert c_nomarker.full_calls == [-10010]

    c_one = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-10010, SYNC_CHANNEL_TITLE),
            _make_fake_dialog(
                -10020,
                f"  {SYNC_CHANNEL_TITLE}  ",
                usernames=[SimpleNamespace(username="inactive", active=False)],
            ),
        ],
        abouts={-10010: "Personal notes", -10020: SYNC_CHANNEL_ABOUT},
    )
    r_one = TelegramReader(manager=_DialogSyncMgr(c_one))  # type: ignore[arg-type]
    assert await r_one.find_managed_sync_channel() == -10020
    assert c_one.full_calls == [-10010, -10020]
    assert c_one.msg_scans == []

    # Channel with an active collectible username in full.chats is treated as public and skipped.
    class _CollectibleClient(_DialogSyncClient):
        async def __call__(self, request: object) -> object:
            cid = int(request.channel)  # type: ignore[attr-defined]
            self.full_calls.append(cid)
            return SimpleNamespace(
                full_chat=SimpleNamespace(about=SYNC_CHANNEL_ABOUT),
                chats=[SimpleNamespace(usernames=[SimpleNamespace(active=True)])],
            )

    c_coll = _CollectibleClient(dialogs=[_make_fake_dialog(-10025, SYNC_CHANNEL_TITLE)], abouts={})
    r_coll = TelegramReader(manager=_DialogSyncMgr(c_coll))  # type: ignore[arg-type]
    assert await r_coll.find_managed_sync_channel() is None

    # 3. Two marked channels: prefer the one that already holds sync segments,
    #    and short-circuit once the lowest-ID candidate with segments is found.
    c_two = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-10050, SYNC_CHANNEL_TITLE),
            _make_fake_dialog(-10030, SYNC_CHANNEL_TITLE),
        ],
        abouts={-10050: SYNC_CHANNEL_ABOUT, -10030: SYNC_CHANNEL_ABOUT},
        segments_by_chat={-10030: [f"{SYNC_FILE_PREFIX}e000001-a1b2c3d4.json"]},
    )
    r_two = TelegramReader(manager=_DialogSyncMgr(c_two))  # type: ignore[arg-type]
    assert await r_two.find_managed_sync_channel() == -10030
    assert c_two.msg_scans == [-10050, -10030]

    c_short = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-10030, SYNC_CHANNEL_TITLE),
            _make_fake_dialog(-10050, SYNC_CHANNEL_TITLE),
        ],
        abouts={-10050: SYNC_CHANNEL_ABOUT, -10030: SYNC_CHANNEL_ABOUT},
        segments_by_chat={
            -10050: [f"{SYNC_FILE_PREFIX}e000001-a1b2c3d4.json"],
            -10030: [f"{SYNC_FILE_PREFIX}e000001-deadbeef.json"],
        },
    )
    r_short = TelegramReader(manager=_DialogSyncMgr(c_short))  # type: ignore[arg-type]
    assert await r_short.find_managed_sync_channel() == -10050
    assert c_short.msg_scans == [-10050]

    # 4. Two marked channels with equal segment presence: deterministic min(chat_id).
    c_tie = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-10030, SYNC_CHANNEL_TITLE),
            _make_fake_dialog(-10050, SYNC_CHANNEL_TITLE),
        ],
        abouts={-10030: SYNC_CHANNEL_ABOUT, -10050: SYNC_CHANNEL_ABOUT},
        segments_by_chat={},
    )
    r_tie = TelegramReader(manager=_DialogSyncMgr(c_tie))  # type: ignore[arg-type]
    assert await r_tie.find_managed_sync_channel() == -10050

    # 5. FloodWaitError propagates and arms FloodGate (never silently treated as not found).
    c_flood = _DialogSyncClient(
        dialogs=[_make_fake_dialog(-10099, SYNC_CHANNEL_TITLE)],
        abouts={},
        full_error=FloodWaitError(request=None, capture=11),
    )
    mgr_flood = _DialogSyncMgr(c_flood)
    r_flood = TelegramReader(manager=mgr_flood)  # type: ignore[arg-type]
    with pytest.raises(FloodWaitError):
        await r_flood.find_managed_sync_channel()
    assert mgr_flood.flood_gate._until > 0.0


async def test_reader_is_owned_broadcast_channel() -> None:
    c_own = _DialogSyncClient(
        dialogs=[
            _make_fake_dialog(-10077, "My Media"),
            _make_fake_dialog(-10078, "My Supergroup", is_group=True),
            _make_fake_dialog(-10021, "My Monoforum", broadcast=False),
            _make_fake_dialog(-10022, "Left Channel", left=True),
            _make_fake_dialog(999, "Saved Messages", is_channel=False, is_user=True, is_self=True),
        ],
        abouts={},
    )
    r_own = TelegramReader(manager=_DialogSyncMgr(c_own))  # type: ignore[arg-type]
    # Cold-cache miss scans once without an extra forced refresh.
    assert await r_own.is_owned_broadcast_channel(-10099) is False
    assert c_own.dialog_scans == 1

    r_own._self_chat_id = 999
    assert await r_own.is_owned_broadcast_channel(-10077) is True
    assert await r_own.is_owned_broadcast_channel(999) is False
    assert await r_own.is_owned_broadcast_channel(True) is False  # type: ignore[arg-type]
    assert await r_own.is_owned_broadcast_channel(-10078) is False
    assert await r_own.is_owned_broadcast_channel(-10021) is False
    assert await r_own.is_owned_broadcast_channel(-10022) is False
    assert c_own.dialog_scans == 4  # each warm miss triggers 1 forced refresh

    # Newly created channel discovered via single forced refresh on warm cache miss.
    c_own.dialogs.append(_make_fake_dialog(-10079, "Fresh Channel"))
    assert await r_own.is_owned_broadcast_channel(-10079) is True
    assert c_own.dialog_scans == 5


async def test_dependencies_share_writer_singleton_without_cycle() -> None:
    from corbula.api import dependencies

    caches = (
        dependencies.get_reader,
        dependencies.get_writer,
        dependencies.get_settings_service,
        dependencies.get_security_service,
        dependencies.get_upload_service,
        dependencies.get_sync_service,
    )
    for fn in caches:
        fn.cache_clear()
    try:
        sync_svc = dependencies.get_sync_service()
        upload_svc = dependencies.get_upload_service()
        writer = dependencies.get_writer()
        reader = dependencies.get_reader()
        settings_svc = dependencies.get_settings_service()

        assert upload_svc._writer is writer
        assert sync_svc._writer is writer
        assert writer._reader is reader
        assert sync_svc._settings_service is settings_svc
    finally:
        for fn in caches:
            fn.cache_clear()


# --------------------------------------------------------------------------- #
# F-08 Phase 3: Auto-compaction, Auto-GC, causal pull, encryption & channel.
# --------------------------------------------------------------------------- #


class _BroadcastFakeTelegram(FakeTelegram):
    """FakeTelegram supporting owned broadcast channels, UTC dates, and scoped GC."""

    def __init__(
        self,
        *,
        broadcast_chats: set[int] | None = None,
        managed_chat_id: int | None = None,
        default_age_seconds: float = 3600.0,
    ) -> None:
        from datetime import UTC, datetime

        self._broadcast_chats = set(broadcast_chats or set())
        if managed_chat_id is not None:
            self._broadcast_chats.add(managed_chat_id)
        super().__init__(allowed_chats={SAVED_MESSAGES_ID} | self._broadcast_chats)
        self._managed_chat_id = managed_chat_id
        self._next_created_chat_id = -1009000
        self._dates: dict[int, datetime | None] = {}
        self._now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        self._default_age_seconds = default_age_seconds
        self.created_channels: list[int] = []
        self.deleted_batches: list[list[int]] = []
        self.count_calls = 0
        self.list_calls = 0

    def _stamp_for_age(self, age_seconds: float | None) -> object:
        from datetime import timedelta

        if age_seconds is None:
            return None
        return self._now - timedelta(seconds=age_seconds)

    async def upload_file(
        self,
        chat_id: int,
        stream: io.BytesIO,
        file_name: str,
        *,
        age_seconds: float | None = -1.0,
    ) -> int:
        msg_id = await super().upload_file(chat_id, stream, file_name)
        eff_age = self._default_age_seconds if age_seconds == -1.0 else age_seconds
        self._dates[msg_id] = self._stamp_for_age(eff_age)  # type: ignore[assignment]
        return msg_id

    async def is_owned_broadcast_channel(self, chat_id: int) -> bool:
        return chat_id in self._broadcast_chats

    async def find_managed_sync_channel(self) -> int | None:
        return self._managed_chat_id

    async def create_sync_channel(self) -> int:
        chat_id = self._next_created_chat_id
        self._next_created_chat_id -= 1
        self._broadcast_chats.add(chat_id)
        self._allowed_chats.add(chat_id)
        self._managed_chat_id = chat_id
        self.created_channels.append(chat_id)
        return chat_id

    async def list_sync_segments(
        self, chat_id: int | None = None, min_id: int = 0
    ) -> list[SyncSegment]:
        self.list_calls += 1
        target = chat_id if chat_id is not None else SAVED_MESSAGES_ID
        return [
            SyncSegment(
                message_id=s.message_id,
                file_name=s.file_name,
                date=self._dates.get(s.message_id),
            )
            for s in self._segments
            if s.chat_id == target
            and s.message_id > min_id
            and s.file_name.startswith(SYNC_FILE_PREFIX)
        ]

    async def count_sync_segments(self, chat_id: int | None = None, stop_at: int = 0) -> int:
        self.count_calls += 1
        return await super().count_sync_segments(chat_id=chat_id, stop_at=stop_at)

    async def delete_channel_sync_segments(
        self, chat_id: int, message_ids: list[int] | tuple[int, ...]
    ) -> int:
        from corbula.telegram.uploader import SyncDeleteNotAllowedError

        if chat_id not in self._broadcast_chats:
            raise SyncDeleteNotAllowedError("not an owned broadcast channel")
        batch = list(message_ids)
        self.deleted_batches.append(batch)
        id_set = set(batch)
        before = len(self._segments)
        self._segments = [
            s for s in self._segments if not (s.chat_id == chat_id and s.message_id in id_set)
        ]
        return before - len(self._segments)


def _broadcast_sync_service(
    db: Database,
    telegram: _BroadcastFakeTelegram,
    passphrase_store: _MemPassphraseStore | None = None,
) -> SyncService:
    from corbula.services.settings_service import SettingsService

    svc = SyncService(
        db=db,
        reader=telegram,  # type: ignore[arg-type]
        writer=telegram,  # type: ignore[arg-type]
        passphrase_store=passphrase_store or _MemPassphraseStore(),
        settings_service=SettingsService(db=db),
    )
    svc._now_utc = lambda: telegram._now  # type: ignore[method-assign]
    return svc


async def test_phase3_delta_counting_compression_v3_v4_and_compaction_trigger(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto
    from corbula.services.sync_service import _SEGMENT_COUNT_KEY, COMPACT_EVERY

    sync_chat = -1005001
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    sync_b = _broadcast_sync_service(db_b, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)

    fs_a = FolderService(db=db_a)
    fs_b = FolderService(db=db_b)

    # 10 local pushes on A + 10 remote pulls from B = COMPACT_EVERY (20) deltas.
    for i in range(10):
        await fs_a.create_folder(f"A-{i}")
        await sync_a.push()
    for i in range(10):
        await fs_b.create_folder(f"B-{i}")
        await sync_b.push()

    pull_res = await sync_a.pull()
    assert pull_res.applied == 10
    assert pull_res.segments == 20  # 10 own echoes + 10 remote deltas
    async with db_a.session() as session:
        count = int((await SettingRepo(session).get(_SEGMENT_COUNT_KEY)) or "0")
    assert count == COMPACT_EVERY
    assert sync_a._gc_handle is not None
    await sync_a._worker.cancel_gc()

    # Large KIND_OPS payload (>= 2 KiB) compresses to v3 plaintext.
    for i in range(25):
        await fs_a.create_folder(f"Bulk-Large-Folder-Name-{i:03d}-" + "x" * 60)
    await sync_a.push()
    await sync_a._worker.cancel_gc()
    large_plain = json.loads(telegram._segments[-1].data.decode("utf-8"))
    assert large_plain["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_PLAIN

    # Run compaction -> uploads v3 compressed -snap- checkpoint with compacted_up_to_msg_id.
    delay = await sync_a.run_gc_sweep()
    assert delay is None  # single verified checkpoint with <=80 deltas waits for 2nd checkpoint
    cp_seg = telegram._segments[-1]
    assert "-snap-" in cp_seg.file_name
    cp_env = json.loads(cp_seg.data.decode("utf-8"))
    assert cp_env["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_PLAIN
    cp_body = sync_crypto.decode_plain_v3(cp_env)
    assert cp_body["kind"] == KIND_SNAPSHOT
    assert cp_body["compacted_up_to_msg_id"] == 21  # includes the large delta pulled before CP
    assert telegram.deleted_batches == []  # young channel preserves redundancy until 2nd CP

    # Pull on B resets B's segment counter and converges identically.
    await sync_b.pull()
    assert await _tree(db_b) == await _tree(db_a)
    async with db_b.session() as session:
        assert (await SettingRepo(session).get(_SEGMENT_COUNT_KEY)) == "0"
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_lossless_backup_preserved_under_2pc_burst(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.sync_service import COMPACT_EVERY

    sync_chat = -1005002
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    sync_b = _broadcast_sync_service(db_b, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    fs_a, fs_b = FolderService(db=db_a), FolderService(db=db_b)

    # First 20 deltas -> CP1 (young channel: no delete yet).
    for i in range(COMPACT_EVERY):
        await fs_a.create_folder(f"Wave1-{i}")
        await sync_a.push()
    await sync_a._worker.cancel_gc()
    await sync_a.run_gc_sweep()
    cp1_id = telegram._segments[-1].message_id
    assert "-snap-" in telegram._segments[-1].file_name
    assert telegram.deleted_batches == []

    # 2-PC burst: 22 intermediate deltas (> K=20, <= 80) before CP2.
    await sync_b.pull()
    assert sync_b._gc_handle is None  # CP1 already verified: no spurious legacy compaction on join
    for i in range(11):
        await fs_a.create_folder(f"BurstA-{i}")
        await sync_a.push()
        await fs_b.create_folder(f"BurstB-{i}")
        await sync_b.push()
    await sync_a.pull()
    await sync_a._worker.cancel_gc()
    await sync_b._worker.cancel_gc()

    intermediate_ids = [s.message_id for s in telegram._segments if s.message_id > cp1_id]
    assert len(intermediate_ids) == 22

    # Compaction creates CP2 and GC deletes ONLY pre-CP1 segments (1..20),
    # preserving CP1 + all 22 intermediate deltas + CP2 for 100% lossless backup.
    assert await sync_a.run_gc_sweep() is None
    cp2_id = telegram._segments[-1].message_id
    assert "-snap-" in telegram._segments[-1].file_name
    assert len(telegram.deleted_batches) == 1
    assert telegram.deleted_batches[0] == list(range(1, cp1_id))
    remaining_ids = [s.message_id for s in telegram._segments]
    assert remaining_ids == [cp1_id, *intermediate_ids, cp2_id]
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_readback_sha256_mismatch_aborts_gc_with_zero_deletes(
    db_a: Database,
) -> None:
    sync_chat = -1005003
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    fs_a = FolderService(db=db_a)

    # Seed >80 deltas so GC would otherwise drain immediately.
    for i in range(85):
        raw = json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "peer-x",
                "kind": KIND_OPS,
                "ops": [_upsert(f"U{i}", f"F{i}", f"0000000001{i:03d}.000000.peer-x")],
            }
        ).encode("utf-8")
        await telegram.upload_file(
            sync_chat, io.BytesIO(raw), f"{SYNC_FILE_PREFIX}e000000-{i:08x}.json"
        )
    await fs_a.create_folder("Local")
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_COMPACT_KEY, "1")

    orig_download = telegram.download_document_bytes

    async def _corrupt_snapshot_readback(
        message_id: int, chat_id: int | None = None
    ) -> bytes | None:
        raw = await orig_download(message_id, chat_id=chat_id)
        if message_id > 85 and raw is not None:
            return raw[:-2] + b"XX"
        return raw

    telegram.download_document_bytes = _corrupt_snapshot_readback  # type: ignore[method-assign]
    assert await sync_a.run_gc_sweep() is None
    assert telegram.deleted_batches == []
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) is None
    await sync_a.cancel_scheduled()


async def test_phase3_legacy_backlog_150_drains_in_two_batches_preserving_concurrent_delta(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.sync_service import _GC_NEXT_BATCH_DELAY, GC_BATCH_LIMIT

    sync_chat = -1005004
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    sync_b = _broadcast_sync_service(db_b, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)

    # Seed 150 legacy segments (IDs 1..150) older than 15 minutes.
    for i in range(1, 151):
        raw = json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "legacy-peer",
                "kind": KIND_OPS,
                "ops": [_upsert(f"L{i}", f"Legacy-{i}", f"0000000001{i:03d}.000000.legacy")],
            }
        ).encode("utf-8")
        await telegram.upload_file(
            sync_chat, io.BytesIO(raw), f"{SYNC_FILE_PREFIX}e000000-{i:08x}.json"
        )
    assert len(telegram._segments) == 150

    # Legacy one-shot migration triggers PENDING_COMPACT_KEY on first pull.
    await sync_a.pull()
    await sync_a._worker.cancel_gc()
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.GC_MIGRATED_KEY) == "1"
        assert await SettingRepo(session).get(sync_log.PENDING_COMPACT_KEY) == "1"

    # Pass 1: compacts at msg 151 (compacted_up_to=150) and deletes first 100 IDs (1..100).
    next_delay = await sync_a.run_gc_sweep()
    assert next_delay == _GC_NEXT_BATCH_DELAY
    assert len(telegram.deleted_batches) == 1
    assert len(telegram.deleted_batches[0]) == GC_BATCH_LIMIT
    assert telegram.deleted_batches[0] == list(range(1, 101))
    cp_id = 151
    assert any(s.message_id == cp_id for s in telegram._segments)

    # Concurrent delta 152 arrives from Peer B between Pass 1 and Pass 2.
    await FolderService(db=db_b).create_folder("Concurrent-152")
    await sync_b.push()
    await sync_b._worker.cancel_gc()
    concurrent_id = telegram._segments[-1].message_id
    assert concurrent_id == 152

    # Pass 2: drains remaining 101..150, NEVER deletes 151 (CP) or 152 (concurrent delta).
    assert await sync_a.run_gc_sweep() is None
    assert len(telegram.deleted_batches) == 2
    assert telegram.deleted_batches[1] == list(range(101, 151))
    assert [s.message_id for s in telegram._segments] == [cp_id, concurrent_id]
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_GC_KEY) is None

    # Peer A pulls concurrent delta 152 cleanly.
    pull_res = await sync_a.pull()
    assert pull_res.applied == 1
    assert any(t[0] == "Concurrent-152" for t in await _tree(db_a))
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_grace_window_defers_delete_and_skips_dateless_segments(
    db_a: Database,
) -> None:
    from datetime import timedelta

    from corbula.services.sync_service import GC_GRACE_SECONDS

    sync_chat = -1005005
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat}, default_age_seconds=300.0)
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)

    # 85 young segments (5 min old < 15 min grace) + 1 segment with date=None.
    for i in range(1, 86):
        raw = json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "peer-y",
                "kind": KIND_OPS,
                "ops": [_upsert(f"Y{i}", f"Young-{i}", f"0000000002{i:03d}.000000.peer-y")],
            }
        ).encode("utf-8")
        age: float | None = None if i == 1 else 300.0
        await telegram.upload_file(
            sync_chat,
            io.BytesIO(raw),
            f"{SYNC_FILE_PREFIX}e000000-{i:08x}.json",
            age_seconds=age,
        )
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_COMPACT_KEY, "1")

    # Compact + GC sweep: <15 min old -> 0 deletes, PENDING_GC_KEY="1", returns ~600s + jitter.
    delay = await sync_a.run_gc_sweep()
    assert delay is not None
    assert (GC_GRACE_SECONDS - 300.0) <= delay <= (GC_GRACE_SECONDS - 300.0 + 25.0)
    assert telegram.deleted_batches == []
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_GC_KEY) == "1"

    # Advance clock past grace window: valid-date segments delete, date=None stays untouched.
    telegram._now += timedelta(seconds=GC_GRACE_SECONDS)
    assert await sync_a.run_gc_sweep() is None
    assert len(telegram.deleted_batches) == 1
    assert 1 not in telegram.deleted_batches[0]
    assert len(telegram.deleted_batches[0]) == 84
    await sync_a.cancel_scheduled()


async def test_phase3_worker_gc_timer_lock_resume_and_flush_never_runs_gc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from corbula.services import sync_worker
    from corbula.services.sync_worker import SyncWorker

    monkeypatch.setattr(sync_worker, "_FLOOD_BUFFER_SECONDS", 0.01)
    locked = True
    gc_calls = 0
    push_calls = 0
    gc_started = asyncio.Event()
    gc_block = asyncio.Event()

    async def _push() -> None:
        nonlocal push_calls
        push_calls += 1

    async def _gc() -> float | None:
        nonlocal gc_calls
        gc_calls += 1
        if gc_calls == 1:
            raise ConnectionError("transient gc error")
        if gc_calls == 2:
            return 0.005
        if gc_calls == 3:
            gc_started.set()
            await gc_block.wait()
        return None

    async def _enabled() -> bool:
        return True

    async def _is_locked() -> bool:
        return locked

    worker = SyncWorker(
        push=_push,
        is_enabled=_enabled,
        is_locked=_is_locked,
        flood_wait_remaining=lambda: 0.0,
        gc_sweep=_gc,
        debounce_seconds=0.01,
        base_retry_seconds=0.005,
        max_retry_seconds=0.01,
        max_retries=2,
    )
    # Earlier schedule_gc replaces later one; later one does not push back earlier one.
    worker.schedule_gc(delay=60.0)
    worker.schedule_gc(delay=0.005)
    worker.schedule_gc(delay=120.0)
    await asyncio.sleep(0.03)
    assert gc_calls == 0  # deferred while locked

    # Unlock resumes GC: attempt 1 fails -> backoff -> attempt 2 returns 0.005 -> attempt 3 blocks.
    locked = False
    worker.notify_unlocked(delay=0.005)
    await asyncio.wait_for(gc_started.wait(), timeout=1.0)
    assert gc_calls == 3

    # flush() cancels in-flight GC task and runs push only (never runs GC).
    await worker.flush(timeout=1.0)
    assert worker.pending_gc_timer is None
    assert push_calls == 1
    assert gc_calls == 3

    # Pending GC timer before flush() is cancelled without firing GC.
    worker.schedule_gc(delay=60.0)
    assert worker.pending_gc_timer is not None
    await worker.flush(timeout=1.0)
    assert worker.pending_gc_timer is None
    assert gc_calls == 3
    await worker.cancel()


async def test_phase3_causal_pull_on_gcd_segments_and_crash_recovery(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto

    sync_chat = -1005006
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)

    # Craft [48 (creates u1, GC'd -> None), 62 (10 bookmarks + subfolder S under u1),
    #        63 (v3 snapshot with u1 and compacted_up_to_msg_id=50)].
    delta_62_ops: list[dict[str, object]] = [
        _upsert("S", "Subfolder", "0000000003000.000000.peer1", parent_uid="u1"),
        *[
            {
                "t": sync_log.OP_LINK_ITEM,
                "hlc": f"0000000003000.{i:06d}.peer1",
                "folder_uid": "u1",
                "chat_id": 100,
                "message_id": 1000 + i,
            }
            for i in range(1, 11)
        ],
    ]
    seg_62_bytes = json.dumps(
        {
            "corbula_sync": SEGMENT_VERSION,
            "epoch": 0,
            "device_id": "peer1",
            "kind": KIND_OPS,
            "ops": delta_62_ops,
        }
    ).encode("utf-8")
    snap_63_env = sync_crypto.encode_plain_v3(
        epoch=0,
        device_id="peer1",
        body={
            "kind": KIND_SNAPSHOT,
            "ops": [_upsert("u1", "Parent", "0000000001000.000000.peer1")],
            "tombstones": [],
            "compacted_up_to_msg_id": 50,
        },
    )
    seg_63_bytes = json.dumps(snap_63_env).encode("utf-8")

    # Populate synthetic IDs 48, 49 (both GC'd), 62 (concurrent delta), 63 (snapshot).
    telegram._segments = [
        _Stored(sync_chat, 48, f"{SYNC_FILE_PREFIX}e000000-00000048.json", b""),
        _Stored(sync_chat, 49, f"{SYNC_FILE_PREFIX}e000000-00000049.json", b""),
        _Stored(sync_chat, 62, f"{SYNC_FILE_PREFIX}e000000-00000062.json", seg_62_bytes),
        _Stored(sync_chat, 63, f"{SYNC_FILE_PREFIX}e000000-snap-00000063.json", seg_63_bytes),
    ]
    downloads: list[int] = []
    fail_62 = False

    async def _download(message_id: int, chat_id: int | None = None) -> bytes | None:
        downloads.append(message_id)
        if message_id in (48, 49):
            return None
        if message_id == 62 and fail_62:
            raise ConnectionError("crash mid-pull")
        for s in telegram._segments:
            if s.message_id == message_id:
                return s.data
        return None

    telegram.download_document_bytes = _download  # type: ignore[method-assign]

    # 1. Normal causal pull: 63 applied before 62, 49 skipped via pre-applied 63,
    #    63 not re-downloaded when reached at the end.
    res = await sync_a.pull()
    assert res.changed is True
    assert (await sync_a.status()).high_watermark == 63
    expected_keys = ",".join(sorted(f"100:{1000 + i}" for i in range(1, 11)))
    assert await _tree(db_a) == [("Parent", None, expected_keys), ("Subfolder", "Parent", "")]
    assert downloads.count(63) == 1  # pre-applied once, never re-downloaded

    # 2. Crash-recovery test on db_b: crash right after pre-applying 63 (while fetching 62)
    #    leaves HWM at 49 (< 62) with u1 materialized; retry recovers all 10 bookmarks + S!
    sync_b = _broadcast_sync_service(db_b, telegram)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    fail_62 = True
    with pytest.raises(ConnectionError, match="crash mid-pull"):
        await sync_b.pull()
    assert (await sync_b.status()).high_watermark == 49
    assert await _tree(db_b) == [("Parent", None, "")]

    fail_62 = False
    res_recover = await sync_b.pull()
    assert res_recover.changed is True
    assert (await sync_b.status()).high_watermark == 63
    assert await _tree(db_b) == [("Parent", None, expected_keys), ("Subfolder", "Parent", "")]
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_reset_epoch_from_fresh_device_and_post_grace_gc(
    db_a: Database, db_b: Database
) -> None:
    from datetime import timedelta

    from corbula.services import sync_crypto
    from corbula.services.sync_service import GC_GRACE_SECONDS

    sync_chat = -1005007
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat}, default_age_seconds=1200.0)
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    sync_a = _broadcast_sync_service(db_a, telegram, store_a)
    sync_b = _broadcast_sync_service(db_b, telegram, store_b)

    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_a.set_encryption("old-pass-p1")
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.EPOCH_KEY, "2")
    fs_a = FolderService(db=db_a)
    for i in range(6):
        await fs_a.create_folder(f"OldE2-{i}")
        await sync_a.push()
    old_ids = [s.message_id for s in telegram._segments]
    assert len(old_ids) == 6

    # Fresh device B (local_epoch=0) forgets P1, configures P2 offline, and resets epoch.
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_encryption("new-pass-p2")
    await FolderService(db=db_b).create_folder("FreshEpoch3")

    # Offline list failure aborts without bumping local EPOCH_KEY.
    orig_list = telegram.list_sync_segments

    async def _offline_list(chat_id: int | None = None, min_id: int = 0) -> list[SyncSegment]:
        raise ConnectionError("telegram unreachable")

    telegram.list_sync_segments = _offline_list  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await sync_b.reset_epoch_and_push()
    assert (await sync_b.status()).epoch == 0
    telegram.list_sync_segments = orig_list  # type: ignore[method-assign]

    # Online reset peeks outer epoch=2 without decrypting P1 -> bumps to epoch=3,
    # uploads verified (C1, C2) as v4, sets PENDING_GC_KEY="1", arms GC timer.
    new_epoch = await sync_b.reset_epoch_and_push()
    assert new_epoch == 3
    st_b = await sync_b.status()
    assert st_b.epoch == 3
    assert st_b.high_watermark == 8  # C1=7, C2=8
    assert sync_b._gc_handle is not None
    await sync_b._worker.cancel_gc()
    c1_env = json.loads(telegram._segments[-2].data.decode("utf-8"))
    c2_env = json.loads(telegram._segments[-1].data.decode("utf-8"))
    assert c1_env["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_ENC
    assert c2_env["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_ENC
    assert c1_env["epoch"] == 3 and c2_env["epoch"] == 3
    async with db_b.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_GC_KEY) == "1"

    # Post-grace GC drains all epoch<3 segments (1..6) while keeping (C1, C2).
    telegram._now += timedelta(seconds=GC_GRACE_SECONDS)
    assert await sync_b.run_gc_sweep() is None
    assert telegram.deleted_batches == [old_ids]
    assert [s.message_id for s in telegram._segments] == [7, 8]
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_configure_encryption_activation_rotation_and_rollback(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto

    sync_chat = -1005008
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    sync_a = _broadcast_sync_service(db_a, telegram, store_a)
    sync_b = _broadcast_sync_service(db_b, telegram, store_b)

    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)

    with pytest.raises(ValueError, match="at least"):
        await sync_a.configure_encryption("short")

    # First-time activation pulls pending plaintext delta from PC2 first, then pushes v4.
    await FolderService(db=db_b).create_folder("PlainBeforeE2EE")
    await sync_b.push()
    st_a = await sync_a.configure_encryption("passphrase-p1")
    assert st_a.encrypted is True and st_a.has_passphrase is True
    assert ("PlainBeforeE2EE", None, "") in await _tree(db_a)
    snap_p1 = json.loads(telegram._segments[-1].data.decode("utf-8"))
    assert snap_p1["corbula_sync"] == sync_crypto.SEGMENT_VERSION_V3_ENC

    # Wrong join passphrase rolls back cleanly; valid P1 joins.
    with pytest.raises(SyncDecryptionError):
        await sync_b.configure_encryption("wrong-join-pass")
    st_b_rollback = await sync_b.status()
    assert st_b_rollback.encrypted is False and st_b_rollback.has_passphrase is False
    await sync_b.configure_encryption("passphrase-p1", push_snapshot=False)

    # Rotation P1 -> P2 pulls pending P1 edit from PC2 first, then pushes v4 under P2.
    await FolderService(db=db_b).create_folder("UnderP1BeforeRotate")
    await sync_b.push()
    await sync_a.configure_encryption("passphrase-p2")
    assert ("UnderP1BeforeRotate", None, "") in await _tree(db_a)
    assert store_a.load() == "passphrase-p2"

    # Wrong P_BAD and offline errors both preserve P1 on PC2; valid P2 switches cleanly.
    with pytest.raises(SyncDecryptionError):
        await sync_b.configure_encryption("wrong-rotated-pass")
    assert store_b.load() == "passphrase-p1"
    orig_list = telegram.list_sync_segments

    async def _fail_list(chat_id: int | None = None, min_id: int = 0) -> list[SyncSegment]:
        raise ConnectionError("offline")

    telegram.list_sync_segments = _fail_list  # type: ignore[method-assign]
    with pytest.raises(ConnectionError):
        await sync_b.configure_encryption("passphrase-p2")
    assert store_b.load() == "passphrase-p1"
    telegram.list_sync_segments = orig_list  # type: ignore[method-assign]

    await sync_b.configure_encryption("passphrase-p2", push_snapshot=False)
    assert store_b.load() == "passphrase-p2"
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_encryption_key_missing_recovery_antidowngrade_and_fresh_join(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto

    sync_chat = -1005010
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    sync_a = _broadcast_sync_service(db_a, telegram, store_a)
    sync_b = _broadcast_sync_service(db_b, telegram, store_b)

    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    await FolderService(db=db_a).create_folder("InitialP1")
    await sync_a.configure_encryption("passphrase-p1")
    await sync_a.configure_encryption("passphrase-p2")
    await sync_b.configure_encryption("passphrase-p2", push_snapshot=False)

    # Recovery from "Key missing": wrong key stays Key missing; right key succeeds.
    sync_b.clear_secrets()
    assert (await sync_b.status()).has_passphrase is False
    await FolderService(db=db_a).create_folder("WhileKeyMissing")
    await sync_a.push()
    with pytest.raises(SyncDecryptionError):
        await sync_b.configure_encryption("wrong-recover-key")
    assert (await sync_b.status()).has_passphrase is False
    await sync_b.configure_encryption("passphrase-p2", push_snapshot=False)
    assert (await sync_b.status()).has_passphrase is True
    assert ("WhileKeyMissing", None, "") in await _tree(db_b)

    # Anti-downgrade guard: encrypted peer rejects plaintext v3 segment.
    v3_downgrade = sync_crypto.encode_plain_v3(
        epoch=0,
        device_id="attacker",
        body={
            "kind": KIND_OPS,
            "ops": [_upsert("EVIL3", "InjectedV3", "0000000009999.000000.attacker")],
        },
    )
    await telegram.upload_file(
        sync_chat,
        io.BytesIO(json.dumps(v3_downgrade).encode("utf-8")),
        f"{SYNC_FILE_PREFIX}e000000-deadbeef.json",
    )
    await sync_b.pull()
    assert ("InjectedV3", None, "") not in await _tree(db_b)

    # Fresh PC3 joining after P1 -> P2 same-epoch rotation recovers to the P2 snapshot.
    db_c = await _fresh_db()
    try:
        sync_c = _broadcast_sync_service(db_c, telegram, _MemPassphraseStore())
        await sync_c.set_settings(enabled=True, chat_id=sync_chat)
        await sync_c.configure_encryption("passphrase-p2", push_snapshot=False)
        assert await _tree(db_c) == await _tree(db_a)
        await sync_c.cancel_scheduled()
    finally:
        await db_c.dispose()
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_ensure_sync_channel_and_anti_clobber_hide(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.settings_service import SettingsService

    telegram = _BroadcastFakeTelegram()
    sync_a = _broadcast_sync_service(db_a, telegram)
    sync_b = _broadcast_sync_service(db_b, telegram)
    settings_a = SettingsService(db=db_a)
    settings_b = SettingsService(db=db_b)

    await settings_a.set_channel_hidden(-1001111, True)

    # PC1 creates Corbula Sync and hides it via SettingsService (included in snapshot).
    st_a, needs_snap = await sync_a.set_settings(enabled=True, auto_create_channel=True)
    assert needs_snap is True and st_a.chat_id is not None
    managed_id = st_a.chat_id
    assert st_a.managed_chat_id == managed_id
    assert st_a.auto_gc_supported is True and st_a.auto_gc_enabled is True
    assert telegram.created_channels == [managed_id]
    assert sorted(await settings_a.get_hidden_channels()) == sorted([-1001111, managed_id])
    await sync_a.push_snapshot()

    # Re-calling ensure_sync_channel reuses existing managed channel with 0 duplicates.
    reused_id, created_again = await sync_a.ensure_sync_channel()
    assert reused_id == managed_id and created_again is False
    assert len(telegram.created_channels) == 1

    # PC2 attaches idempotently and hides locally WITHOUT HLC/WAL so pull() adopts PC1's list.
    st_b, _ = await sync_b.set_settings(enabled=True, auto_create_channel=True)
    assert st_b.chat_id == managed_id and st_b.managed_chat_id == managed_id
    assert len(telegram.created_channels) == 1
    assert await settings_b.get_hidden_channels() == [managed_id]
    async with db_b.session() as session:
        assert await SettingRepo(session).get(sync_log.setting_hlc_key("hidden_channels")) is None
    await sync_b.pull()
    assert sorted(await settings_b.get_hidden_channels()) == sorted([-1001111, managed_id])
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_channel_customization_zero_rpc_status_and_segment_count(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services.settings_service import SettingsService

    custom_chat = -1007777
    telegram = _BroadcastFakeTelegram(broadcast_chats={custom_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    sync_b = _broadcast_sync_service(db_b, telegram)
    settings_a = SettingsService(db=db_a)

    st_a, _ = await sync_a.set_settings(enabled=True, auto_create_channel=True)
    managed_id = st_a.chat_id
    assert managed_id is not None
    await sync_b.set_settings(enabled=True, auto_create_channel=True)
    await sync_a.push_snapshot()

    # status() and segment_count() make ZERO Telegram RPCs when Auto-GC is active.
    prev_lists = telegram.list_calls
    prev_counts = telegram.count_calls
    st_local = await sync_a.status()
    assert st_local.auto_gc_supported is True and st_local.auto_gc_enabled is True
    sc_auto = await sync_a.segment_count()
    assert sc_auto == SegmentCount(count=0, threshold=0, over=False, chat_id=managed_id)
    assert telegram.list_calls == prev_lists
    assert telegram.count_calls == prev_counts

    # Disabling auto_gc re-enables segment_count() scan on Telegram.
    st_no_gc, _ = await sync_a.set_settings(auto_gc=False)
    assert st_no_gc.auto_gc_enabled is False
    assert (await sync_a.segment_count()).count == 1
    assert telegram.count_calls == prev_counts + 1

    # Switching to custom broadcast channel pulls old channel first & does not auto-hide it.
    await FolderService(db=db_b).create_folder("BeforeSwitch")
    await sync_b.push()
    st_custom, needs_snap = await sync_a.set_settings(chat_id=custom_chat, auto_gc=True)
    assert needs_snap is True and st_custom.chat_id == custom_chat
    assert st_custom.auto_gc_supported is True and st_custom.high_watermark == 0
    assert ("BeforeSwitch", None, "") in await _tree(db_a)
    assert custom_chat not in await settings_a.get_hidden_channels()

    # Switching to Saved Messages normalizes chat_id to None and disables Auto-GC.
    st_saved, _ = await sync_a.set_settings(chat_id=SAVED_MESSAGES_ID)
    assert st_saved.chat_id is None and st_saved.auto_gc_supported is False
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_c2_fallback_and_transport_refusal(db_a: Database) -> None:
    from corbula.services import sync_crypto
    from corbula.telegram.uploader import SyncDeleteNotAllowedError

    sync_chat = -1005009
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram, _MemPassphraseStore())

    # configure_encryption while disabled saves creds with 0 RPCs; large encrypted op uses v4.
    st_dis = await sync_a.configure_encryption("offline-init-pass")
    assert st_dis.encrypted is True and telegram.list_calls == 0
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    fs_a = FolderService(db=db_a)
    for i in range(25):
        await fs_a.create_folder(f"EncBulk-{i:03d}-" + "z" * 60)
    await sync_a.push()
    await sync_a._worker.cancel_gc()
    assert (
        json.loads(telegram._segments[-1].data.decode("utf-8"))["corbula_sync"]
        == sync_crypto.SEGMENT_VERSION_V3_ENC
    )

    # C2 upload failure on reset_epoch keeps C1 authoritative and clears pending snapshot flag.
    orig_upload = telegram.upload_file
    upload_n = 0

    async def _fail_c2(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        nonlocal upload_n
        upload_n += 1
        if upload_n == 2:
            raise RuntimeError("transient c2 drop")
        return await orig_upload(chat_id, stream, file_name)

    telegram.upload_file = _fail_c2  # type: ignore[method-assign]
    assert await sync_a.reset_epoch_and_push() == 1
    await sync_a._worker.cancel_gc()
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_SNAPSHOT_KEY) is None
        assert await SettingRepo(session).get(sync_log.PENDING_GC_KEY) == "1"
    telegram.upload_file = orig_upload  # type: ignore[method-assign]

    # SyncDeleteNotAllowedError disables auto_gc_supported cleanly without retrying.
    async def _refuse_delete(chat_id: int, message_ids: list[int] | tuple[int, ...]) -> int:
        raise SyncDeleteNotAllowedError("converted to supergroup")

    telegram.delete_channel_sync_segments = _refuse_delete  # type: ignore[method-assign]
    assert await sync_a.run_gc_sweep() is None
    assert (await sync_a.status()).auto_gc_supported is False
    await sync_a.cancel_scheduled()


async def test_phase3_gc_burst_cooldown_cap(
    db_a: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    from corbula.services import sync_crypto
    from corbula.services import sync_service as sync_mod

    sync_chat = -1005011
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram, _MemPassphraseStore())
    await sync_a.configure_encryption("offline-init-pass")
    await sync_a.set_settings(enabled=True, auto_gc=True, chat_id=sync_chat)

    monkeypatch.setattr(sync_mod, "GC_MAX_BATCHES_PER_RUN", 1)
    deleted_batches: list[list[int]] = []

    async def _ok_delete(chat_id: int, message_ids: list[int] | tuple[int, ...]) -> int:
        deleted_batches.append(list(message_ids))
        return len(message_ids)

    telegram.delete_channel_sync_segments = _ok_delete  # type: ignore[method-assign]
    telegram._segments = [
        _Stored(sync_chat, i, f"{SYNC_FILE_PREFIX}e000000-{i:08x}.json", b"{}")
        for i in range(1, 111)
    ]
    for i in range(1, 111):
        telegram._dates[i] = telegram._stamp_for_age(3600.0)  # type: ignore[assignment]
    cp_env = sync_crypto.encrypt_segment_v4(
        epoch=1,
        device_id=(await sync_a.status()).device_id,
        body={"kind": KIND_SNAPSHOT, "ops": [], "tombstones": [], "compacted_up_to_msg_id": 110},
        passphrase="offline-init-pass",
        salt=sync_crypto.generate_salt(),
    )
    cp_bytes = json.dumps(cp_env).encode("utf-8")
    telegram._segments.append(
        _Stored(sync_chat, 200, f"{SYNC_FILE_PREFIX}e000001-snap-00000200.json", cp_bytes)
    )
    telegram._dates[200] = telegram._stamp_for_age(3600.0)  # type: ignore[assignment]
    async with db_a.write_session() as session:
        settings = SettingRepo(session)
        await settings.set(sync_log.EPOCH_KEY, "1")
        await settings.set(sync_log.PENDING_GC_KEY, "1")
        await settings.set(sync_log.AUTO_GC_SUPPORTED_KEY, "1")
        await sync_a._record_verified_snapshot(
            session,
            sync_mod._VerifiedSnapshot(
                msg_id=200,
                epoch=1,
                compacted_up_to_msg_id=110,
                sha256=hashlib.sha256(cp_bytes).hexdigest(),
            ),
        )
    assert await sync_a.run_gc_sweep() == sync_mod._GC_BURST_COOLDOWN_SECONDS
    assert len(deleted_batches) == 1 and len(deleted_batches[0]) == sync_mod.GC_BATCH_LIMIT
    await sync_a.cancel_scheduled()


async def test_phase3_worker_gc_halts_on_fatal_error_flood_and_retry_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from corbula.services import sync_worker as worker_mod
    from corbula.services.sync_worker import SyncWorker

    monkeypatch.setattr(worker_mod, "_FLOOD_BUFFER_SECONDS", 0.01)
    fatal_calls = 0

    async def _noop_push() -> None:
        return None

    async def _enabled() -> bool:
        return True

    async def _fatal_gc() -> float | None:
        nonlocal fatal_calls
        fatal_calls += 1
        raise ChatNotAllowedError("no longer allowed")

    w_fatal = SyncWorker(
        push=_noop_push,
        is_enabled=_enabled,
        gc_sweep=_fatal_gc,
        base_retry_seconds=0.005,
        max_retries=3,
    )
    w_fatal.schedule_gc(delay=0.005)
    await asyncio.sleep(0.04)
    assert fatal_calls == 1 and w_fatal.pending_gc_timer is None
    await w_fatal.cancel()

    fail_gc_calls = 0
    flood_left = 0.03

    async def _always_fail_gc() -> float | None:
        nonlocal fail_gc_calls
        fail_gc_calls += 1
        raise ConnectionError("gc down")

    w_cap = SyncWorker(
        push=_noop_push,
        is_enabled=_enabled,
        flood_wait_remaining=lambda: flood_left,
        gc_sweep=_always_fail_gc,
        base_retry_seconds=0.005,
        max_retry_seconds=0.01,
        max_retries=1,
    )
    w_cap.schedule_gc(delay=0.005)
    await asyncio.sleep(0.015)
    assert fail_gc_calls == 0  # deferred while flood_left > 0
    flood_left = 0.0
    await asyncio.sleep(0.08)
    assert fail_gc_calls == 2  # initial attempt + 1 retry
    assert w_cap.pending_gc_timer is None
    await w_cap.cancel()


async def test_phase3_review_same_epoch_recovery_preserves_intermediate_deltas_and_clamps(
    db_a: Database, db_b: Database
) -> None:
    from corbula.services import sync_crypto

    sync_chat = -1005012
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    store_b = _MemPassphraseStore()
    store_b.store("passphrase-p2")
    sync_b = _broadcast_sync_service(db_b, telegram, store_b)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    async with db_b.write_session() as session:
        await SettingRepo(session).set(sync_log.ENCRYPTED_KEY, "1")

    salt1 = sync_crypto.generate_salt()
    salt2 = sync_crypto.generate_salt()
    p1_50 = json.dumps(
        sync_crypto.encrypt_segment(
            epoch=0,
            device_id="peer1",
            body={"kind": KIND_OPS, "ops": [_upsert("U50", "Old50", "0000000001000.000000.p1")]},
            passphrase="passphrase-p1",
            salt=salt1,
        )
    ).encode("utf-8")
    p1_51 = json.dumps(
        sync_crypto.encrypt_segment(
            epoch=0,
            device_id="peer1",
            body={"kind": KIND_OPS, "ops": [_upsert("U51", "Old51", "0000000001001.000000.p1")]},
            passphrase="passphrase-p1",
            salt=salt1,
        )
    ).encode("utf-8")
    p2_52 = json.dumps(
        sync_crypto.encrypt_segment(
            epoch=0,
            device_id="peer2",
            body={
                "kind": KIND_OPS,
                "ops": [_upsert("U52", "IntermP2", "0000000002000.000000.p2")],
            },
            passphrase="passphrase-p2",
            salt=salt2,
        )
    ).encode("utf-8")
    p2_53_snap = json.dumps(
        sync_crypto.encrypt_segment_v4(
            epoch=0,
            device_id="peer1",
            body={
                "kind": KIND_SNAPSHOT,
                "ops": [_upsert("U50", "FromSnap", "0000000001500.000000.p1")],
                "tombstones": [],
                "compacted_up_to_msg_id": 51,
            },
            passphrase="passphrase-p2",
            salt=salt2,
        )
    ).encode("utf-8")

    telegram._segments = [
        _Stored(sync_chat, 50, f"{SYNC_FILE_PREFIX}e000000-00000050.json", p1_50),
        _Stored(sync_chat, 51, f"{SYNC_FILE_PREFIX}e000000-00000051.json", p1_51),
        _Stored(sync_chat, 52, f"{SYNC_FILE_PREFIX}e000000-00000052.json", p2_52),
        _Stored(sync_chat, 53, f"{SYNC_FILE_PREFIX}e000000-snap-00000053.json", p2_53_snap),
    ]
    downloads: list[int] = []
    orig_dl = telegram.download_document_bytes

    async def _track_dl(message_id: int, chat_id: int | None = None) -> bytes | None:
        downloads.append(message_id)
        return await orig_dl(message_id, chat_id=chat_id)

    telegram.download_document_bytes = _track_dl  # type: ignore[method-assign]
    res = await sync_b.pull()
    assert res.changed is True
    assert (await sync_b.status()).high_watermark == 53
    names = {name for name, _, _ in await _tree(db_b)}
    assert names == {"FromSnap", "IntermP2"}
    assert downloads.count(53) == 1  # pre-applied once, not re-downloaded

    # Spoofed compacted_up_to_msg_id > seg.message_id is clamped to seg.message_id - 1.
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    spoof_snap = json.dumps(
        sync_crypto.encode_plain_v3(
            epoch=0,
            device_id="peer1",
            body={
                "kind": KIND_SNAPSHOT,
                "ops": [_upsert("S63", "Clamped", "0000000003000.000000.p1")],
                "tombstones": [],
                "compacted_up_to_msg_id": 999999,
            },
        )
    ).encode("utf-8")
    telegram._segments = [
        _Stored(sync_chat, 60, f"{SYNC_FILE_PREFIX}e000000-00000060.json", b""),
        _Stored(sync_chat, 63, f"{SYNC_FILE_PREFIX}e000000-snap-00000063.json", spoof_snap),
        _Stored(sync_chat, 64, f"{SYNC_FILE_PREFIX}e000000-00000064.json", b""),
    ]

    async def _dl_missing(message_id: int, chat_id: int | None = None) -> bytes | None:
        if message_id in (60, 64):
            return None
        return spoof_snap if message_id == 63 else None

    telegram.download_document_bytes = _dl_missing  # type: ignore[method-assign]
    await sync_a.pull()
    # 60 recovered via 63, 63 reached, 64 must NOT be skipped despite spoofed 999999.
    assert (await sync_a.status()).high_watermark == 63
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_review_encryption_clears_verified_snapshots_and_retries_failed_push(
    db_a: Database, db_b: Database
) -> None:
    sync_chat = -1005013
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram, _MemPassphraseStore())
    sync_b = _broadcast_sync_service(db_b, telegram, _MemPassphraseStore())
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)

    # Seed verified plaintext checkpoint on A and pull it on B.
    await FolderService(db=db_a).create_folder("PlainRoot")
    await sync_a.push()
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_COMPACT_KEY, "1")
    await sync_a.run_gc_sweep()
    await sync_b.pull()
    async with db_a.session() as session:
        plain_verified = await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY)
    async with db_b.session() as session:
        b_plain_verified = await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY)
    assert plain_verified is not None and b_plain_verified is not None

    # Activating E2EE clears stale plaintext verified snapshots and records the new v4 snapshot.
    await sync_a.configure_encryption("passphrase-p1")
    async with db_a.session() as session:
        p1_verified = await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY)
    assert p1_verified is not None and p1_verified != plain_verified

    # Failed join rollback on B restores prior verified snapshots cleanly.
    with pytest.raises(SyncDecryptionError):
        await sync_b.configure_encryption("wrong-pass-join")
    async with db_b.session() as session:
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) == b_plain_verified

    # Transient snapshot upload failure on P1 -> P2 rotation sets PENDING_SNAPSHOT_KEY & retries.
    orig_upload = telegram.upload_file

    async def _fail_upload(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        raise ConnectionError("upload drop")

    telegram.upload_file = _fail_upload  # type: ignore[method-assign]
    st_rot = await sync_a.configure_encryption("passphrase-p2")
    assert st_rot.last_error is not None
    assert sync_a._push_handle is not None
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_SNAPSHOT_KEY) == "1"
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) is None
    await sync_a.cancel_scheduled()

    # Subsequent push uploads the pending P2 snapshot and clears PENDING_SNAPSHOT_KEY.
    telegram.upload_file = orig_upload  # type: ignore[method-assign]
    res = await sync_a.push()
    assert res.segment_uploaded is True
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_SNAPSHOT_KEY) is None
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) is not None

    # disable_encryption clears encrypted verified snapshots too.
    await sync_a.disable_encryption()
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) is None
    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()


async def test_phase3_review_auto_create_records_hidden_hlc_and_cancels_gc_on_switch(
    db_a: Database,
) -> None:
    custom_chat = -1007788
    telegram = _BroadcastFakeTelegram(broadcast_chats={custom_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)

    # Pre-seed an old HLC for hidden_channels before enabling sync with auto_create_channel.
    old_hlc = "0000000001000.000000.olddev"
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.setting_hlc_key("hidden_channels"), old_hlc)

    st_a, _ = await sync_a.set_settings(enabled=True, auto_create_channel=True)
    assert st_a.chat_id is not None
    async with db_a.session() as session:
        new_hlc = await SettingRepo(session).get(sync_log.setting_hlc_key("hidden_channels"))
        _, pending_ops = await sync_log.list_pending_ops(session)
    assert new_hlc is not None and new_hlc > old_hlc
    assert any(op["t"] == sync_log.OP_UPSERT_SETTING for op in pending_ops)

    # Switching channel cancels an armed GC timer from the previous channel.
    sync_a.schedule_gc(delay=60.0)
    assert sync_a._gc_handle is not None
    await sync_a.set_settings(chat_id=custom_chat)
    assert sync_a._gc_handle is None

    # Re-enabling auto_gc while PENDING_GC_KEY="1" re-arms the GC timer immediately.
    await sync_a.set_settings(auto_gc=False)
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_GC_KEY, "1")
    await sync_a.set_settings(auto_gc=True)
    assert sync_a._gc_handle is not None
    await sync_a.cancel_scheduled()


async def test_phase3_review_epoch_reset_hwm_race_retry_and_compact_readback_failure(
    db_a: Database,
) -> None:
    from corbula.services import sync_crypto
    from corbula.services.sync_service import _SEGMENT_COUNT_KEY

    sync_chat = -1005014
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)

    for i in range(1, 5):
        raw = json.dumps(
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": 0,
                "device_id": "peer-old",
                "kind": KIND_OPS,
                "ops": [_upsert(f"E{i}", f"Old-{i}", f"000000000100{i}.000000.peer")],
            }
        ).encode("utf-8")
        await telegram.upload_file(
            sync_chat, io.BytesIO(raw), f"{SYNC_FILE_PREFIX}e000000-{i:08x}.json"
        )

    # 1. C1 upload failure on reset_epoch advances HWM to max_remote_msg_id (4) so push() retry
    #    uploads C1 with compacted_up_to_msg_id == 4 (not 0).
    orig_upload = telegram.upload_file

    async def _fail_once(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        raise ConnectionError("c1 failed")

    telegram.upload_file = _fail_once  # type: ignore[method-assign]
    assert await sync_a.reset_epoch_and_push() == 1
    assert (await sync_a.status()).high_watermark == 4
    telegram.upload_file = orig_upload  # type: ignore[method-assign]
    await sync_a.push()
    await sync_a._worker.cancel_gc()
    c1_body = sync_crypto.decode_plain_v3(json.loads(telegram._segments[-1].data.decode("utf-8")))
    assert c1_body["compacted_up_to_msg_id"] == 4

    # 2. Intervening message before C1 upload must not be skipped by HWM.
    async def _inject_peer_before_c1(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        if "-snap-" in file_name:
            peer_raw = json.dumps(
                {
                    "corbula_sync": SEGMENT_VERSION,
                    "epoch": 2,
                    "device_id": "peer-race",
                    "kind": KIND_OPS,
                    "ops": [_upsert("R1", "Raced", "0000000009000.000000.race")],
                }
            ).encode("utf-8")
            await orig_upload(
                chat_id, io.BytesIO(peer_raw), f"{SYNC_FILE_PREFIX}e000002-abcd0001.json"
            )
            telegram.upload_file = orig_upload  # type: ignore[method-assign]
        return await orig_upload(chat_id, stream, file_name)

    telegram.upload_file = _inject_peer_before_c1  # type: ignore[method-assign]
    assert await sync_a.reset_epoch_and_push() == 2
    await sync_a._worker.cancel_gc()
    assert (await sync_a.status()).high_watermark == 5  # stopped before peer-race msg 6
    pull_raced = await sync_a.pull()
    assert pull_raced.applied == 1
    assert ("Raced", None, "") in await _tree(db_a)

    # 3. Failed read-back in _compact_locked keeps PENDING_COMPACT_KEY and segment count intact.
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_COMPACT_KEY, "1")
        await SettingRepo(session).set(_SEGMENT_COUNT_KEY, "20")

    async def _bad_dl(message_id: int, chat_id: int | None = None) -> bytes | None:
        return b"corrupted"

    telegram.download_document_bytes = _bad_dl  # type: ignore[method-assign]
    assert await sync_a.run_gc_sweep() is None
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_COMPACT_KEY) == "1"
        assert await SettingRepo(session).get(_SEGMENT_COUNT_KEY) == "20"
    await sync_a.cancel_scheduled()


async def test_phase3_review_gc_single_cp_reverify_naive_dates_and_skew(
    db_a: Database,
) -> None:
    from datetime import datetime, timedelta

    from corbula.services import sync_service as sync_mod

    sync_chat = -1005015
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)

    # Single checkpoint (prev_cp is None) protecting old-epoch segments MUST re-verify read-back.
    telegram._segments = [
        _Stored(sync_chat, 1, f"{SYNC_FILE_PREFIX}e000000-00000001.json", b"{}"),
        _Stored(sync_chat, 2, f"{SYNC_FILE_PREFIX}e000001-snap-00000002.json", b"corrupt-cp"),
    ]
    # Naive datetime on segment 1 should be handled without TypeError.
    telegram._dates[1] = datetime(2026, 5, 1, 10, 0)  # naive UTC
    telegram._dates[2] = telegram._now
    async with db_a.write_session() as session:
        settings = SettingRepo(session)
        await settings.set(sync_log.EPOCH_KEY, "1")
        await settings.set(sync_log.PENDING_GC_KEY, "1")
        await settings.set(sync_log.AUTO_GC_SUPPORTED_KEY, "1")
        await sync_a._record_verified_snapshot(
            session,
            sync_mod._VerifiedSnapshot(
                msg_id=2, epoch=1, compacted_up_to_msg_id=1, sha256="a" * 64
            ),
        )
    assert await sync_a.run_gc_sweep() is None
    assert telegram.deleted_batches == []  # corrupt sole CP aborted GC safely
    async with db_a.session() as session:
        remaining = sync_mod._parse_verified_snapshots(
            await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY)
        )
        assert remaining == []

    # Future-skewed segment date caps grace retry delay at GC_GRACE_SECONDS + jitter.
    future_seg = SyncSegment(
        message_id=9,
        file_name=f"{SYNC_FILE_PREFIX}e000001-00000009.json",
        date=telegram._now + timedelta(days=30),
    )
    elig, waiting = sync_a._partition_gc_grace([future_seg])
    assert elig == [] and len(waiting) == 1
    assert sync_a._grace_retry_delay(waiting) <= (
        sync_mod.GC_GRACE_SECONDS + sync_mod._GC_GRACE_JITTER_MAX + 1.0
    )
    await sync_a.cancel_scheduled()


async def test_phase3_review_worker_cancel_ordering_and_bounded_flush() -> None:
    from corbula.services.sync_worker import SyncWorker

    push_started = asyncio.Event()
    gc_started = asyncio.Event()

    async def _push_spawns_gc() -> None:
        push_started.set()
        try:
            await asyncio.sleep(5.0)
        finally:
            worker.schedule_gc(delay=60.0)

    async def _stubborn_gc() -> float | None:
        gc_started.set()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
            raise
        return None

    async def _enabled() -> bool:
        return True

    worker = SyncWorker(
        push=_push_spawns_gc,
        is_enabled=_enabled,
        gc_sweep=_stubborn_gc,
        debounce_seconds=0.005,
    )
    worker._last_error = "keep-me"
    worker.schedule(delay=0.005)
    await asyncio.wait_for(push_started.wait(), timeout=1.0)
    await worker.cancel(clear_error=False)
    assert worker.last_error == "keep-me"
    assert worker.pending_gc_timer is None

    worker.schedule_gc(delay=0.005)
    await asyncio.wait_for(gc_started.wait(), timeout=1.0)
    await worker.flush(timeout=0.03)
    assert worker.pending_gc_timer is None
    await worker.cancel()


async def test_phase7_audit_offline_disable_and_pending_snapshot_readback_isolation(
    db_a: Database,
) -> None:
    sync_chat = -1005016
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    sync_a = _broadcast_sync_service(db_a, telegram)
    await sync_a.set_settings(enabled=True, chat_id=sync_chat)

    # 1. Transient read-back failure after pending_snapshot upload must not fail push().
    async with db_a.write_session() as session:
        await SettingRepo(session).set(sync_log.PENDING_SNAPSHOT_KEY, "1")

    orig_dl = telegram.download_document_bytes

    async def _fail_readback(message_id: int, chat_id: int | None = None) -> bytes | None:
        raise ConnectionError("read-back blip")

    telegram.download_document_bytes = _fail_readback  # type: ignore[method-assign]
    push_res = await sync_a.push()
    assert push_res.segment_uploaded is True
    assert (await sync_a.status()).last_error is None
    async with db_a.session() as session:
        assert await SettingRepo(session).get(sync_log.PENDING_SNAPSHOT_KEY) is None
        assert await SettingRepo(session).get(sync_log.VERIFIED_SNAPSHOTS_KEY) is None
    telegram.download_document_bytes = orig_dl  # type: ignore[method-assign]

    # 2. Disabling sync with unchanged chat_id succeeds offline, while changing to
    #    a disallowed channel while disabled still raises ChatNotAllowedError.
    orig_saved = telegram.get_saved_messages
    orig_allowed = telegram.is_allowed_chat

    async def _offline(*_args: object, **_kwargs: object) -> object:
        raise ConnectionError("telegram offline")

    telegram.get_saved_messages = _offline  # type: ignore[method-assign]
    telegram.is_allowed_chat = _offline  # type: ignore[method-assign]
    st_off, needs_snap = await sync_a.set_settings(enabled=False, chat_id=sync_chat)
    assert st_off.enabled is False
    assert st_off.chat_id == sync_chat
    assert needs_snap is False

    telegram.get_saved_messages = orig_saved  # type: ignore[method-assign]
    telegram.is_allowed_chat = orig_allowed  # type: ignore[method-assign]
    with pytest.raises(ChatNotAllowedError):
        await sync_a.set_settings(enabled=False, chat_id=-100999999)
    await sync_a.cancel_scheduled()


async def test_phase7_audit_encrypted_channel_pull_latches_fail_closed_and_epoch_retry(
    db_a: Database, db_b: Database
) -> None:
    sync_chat = -1005017
    telegram = _BroadcastFakeTelegram(broadcast_chats={sync_chat})
    store_a = _MemPassphraseStore()
    store_b = _MemPassphraseStore()
    sync_a = _broadcast_sync_service(db_a, telegram, store_a)
    sync_b = _broadcast_sync_service(db_b, telegram, store_b)

    await sync_a.set_settings(enabled=True, chat_id=sync_chat)
    await FolderService(db=db_a).create_folder("SecretRoot")
    await sync_a.configure_encryption("shared-secret-key")

    # 1. Fresh peer B pulls from the encrypted channel without a passphrase:
    #    must fail closed (ENCRYPTED_KEY="1", Key missing) so subsequent pushes
    #    cannot leak plaintext into the encrypted channel.
    await sync_b.set_settings(enabled=True, chat_id=sync_chat)
    with pytest.raises(SyncDecryptionError):
        await sync_b.pull()
    st_b = await sync_b.status()
    assert st_b.encrypted is True and st_b.has_passphrase is False

    await FolderService(db=db_b).create_folder("MustNotLeakPlaintext")
    segs_before = len(telegram._segments)
    with pytest.raises(SyncEncryptionKeyMissingError):
        await sync_b.push()
    assert len(telegram._segments) == segs_before

    # Wrong passphrase keeps B fail-closed (encrypted=True, has_passphrase=False);
    # right passphrase unlocks and merges A's tree cleanly.
    with pytest.raises(SyncDecryptionError):
        await sync_b.configure_encryption("wrong-passphrase-xyz", push_snapshot=False)
    st_b_wrong = await sync_b.status()
    assert st_b_wrong.encrypted is True and st_b_wrong.has_passphrase is False

    st_b_ok = await sync_b.configure_encryption("shared-secret-key", push_snapshot=False)
    assert st_b_ok.encrypted is True and st_b_ok.has_passphrase is True
    assert ("SecretRoot", None, "") in await _tree(db_b)

    # 2. Failed C1 upload during reset_epoch_and_push schedules background retry.
    orig_upload = telegram.upload_file

    async def _fail_upload(chat_id: int, stream: io.BytesIO, file_name: str) -> int:
        raise ConnectionError("epoch upload drop")

    telegram.upload_file = _fail_upload  # type: ignore[method-assign]
    assert await sync_a.reset_epoch_and_push() == 1
    assert sync_a._push_handle is not None
    telegram.upload_file = orig_upload  # type: ignore[method-assign]

    await sync_a.cancel_scheduled()
    await sync_b.cancel_scheduled()
