"""P-01 tests: persistent SQLite L2 message cache and batched resolution."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from corbula.db.models import CachedMessage
from corbula.db.repositories import CachedMessageRepo
from corbula.db.session import Database
from corbula.telegram.client import FloodGate
from corbula.telegram.readers import TelegramReader

pytestmark = pytest.mark.asyncio


def _tl_msg(
    chat_id: int,
    msg_id: int,
    *,
    name: str = "clip.mp4",
    mime: str = "video/mp4",
    size: int = 1024,
    text: str = "caption",
    pinned: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=msg_id,
        chat_id=chat_id,
        date=datetime(2026, 3, 1, 12, 0, tzinfo=UTC),
        message=text,
        pinned=pinned,
        media=None,
        file=SimpleNamespace(name=name, mime_type=mime, size=size, media=object()),
    )


class _BatchClient:
    def __init__(self, messages: dict[tuple[int, int], SimpleNamespace]) -> None:
        self.messages = dict(messages)
        self.calls: list[tuple[int, int | list[int]]] = []

    async def get_messages(self, *, entity: int, ids: int | list[int]) -> Any:
        self.calls.append((entity, ids))
        if isinstance(ids, list):
            return [self.messages.get((entity, mid)) for mid in ids]
        return self.messages.get((entity, ids))


class _FakeManager:
    def __init__(self, client: _BatchClient) -> None:
        self._client = client
        self.flood_gate = FloodGate()

    async def get(self) -> _BatchClient:
        return self._client


async def test_cached_message_repo_batch_crud_and_chunking(db: Database) -> None:
    # Exceed _CHUNK_SIZE (400) to verify chunked IN queries stay under SQLite's bind cap.
    total = 450
    payloads = [
        CachedMessage(
            chat_id=-100,
            message_id=i,
            mime="video/mp4",
            file_name=f"v{i}.mp4",
            size=i * 10,
            thumb_path="/thumb/initial.jpg" if i == 1 else None,
            preview_json='{"v":1}',
        )
        for i in range(1, total + 1)
    ]
    async with db.write_session() as session:
        repo = CachedMessageRepo(session)
        await repo.upsert_many(payloads)

    async with db.session() as session:
        repo = CachedMessageRepo(session)
        rows = await repo.get_many([(-100, i) for i in range(1, total + 1)])
        assert len(rows) == total
        assert rows[(-100, 1)].thumb_path == "/thumb/initial.jpg"
        assert await repo.get_many([]) == {}

    # Upsert update preserves existing thumb_path when payload.thumb_path is None.
    async with db.write_session() as session:
        repo = CachedMessageRepo(session)
        await repo.upsert_many(
            [
                CachedMessage(
                    chat_id=-100,
                    message_id=1,
                    mime="video/x-matroska",
                    file_name="v1.mkv",
                    size=999,
                    thumb_path=None,
                    preview_json='{"v":1,"text":"updated"}',
                )
            ]
        )

    async with db.session() as session:
        repo = CachedMessageRepo(session)
        row = await repo.get(-100, 1)
        assert row is not None
        assert row.file_name == "v1.mkv"
        assert row.size == 999
        assert row.thumb_path == "/thumb/initial.jpg"

    async with db.write_session() as session:
        repo = CachedMessageRepo(session)
        assert await repo.delete_ref(-100, 1) is True
        assert await repo.delete_ref(-100, 1) is False
        removed = await repo.delete_many([(-100, i) for i in range(2, total + 1)])
        assert removed == total - 1
        assert await repo.delete_many([]) == 0


async def test_resolve_messages_batches_per_chat_and_persists_to_l2(db: Database) -> None:
    msgs = {
        (-1001, 1): _tl_msg(-1001, 1, name="a.mp4", size=100, text="hi", pinned=True),
        (-1001, 2): _tl_msg(-1001, 2, name="b.mp4", size=200, text="x" * 5000),
        (-1002, 10): _tl_msg(-1002, 10, name="c.pdf", mime="application/pdf", size=300),
    }
    client = _BatchClient(msgs)
    reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]

    refs = [(-1001, 1), (-1001, 2), (-1001, 99), (-1002, 10), (-1001, 1)]
    first = await reader.resolve_messages(refs)
    assert set(first) == {(-1001, 1), (-1001, 2), (-1002, 10)}
    assert first[(-1001, 1)].is_pinned is True
    assert first[(-1001, 1)].has_thumb is True
    assert first[(-1001, 1)].text == "hi"
    assert len(client.calls) == 2  # 1 batch RPC for -1001, 1 RPC for -1002
    assert client.calls[0] == (-1001, [1, 2, 99])
    assert client.calls[1] == (-1002, 10)

    # New TelegramReader instance (empty L1 RAM, simulating app restart) -> 0 Telegram RPCs.
    client.calls.clear()
    restarted = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]
    warm = await restarted.resolve_messages([(-1001, 1), (-1001, 2), (-1002, 10)])
    assert client.calls == []
    assert warm[(-1001, 1)] == first[(-1001, 1)]
    assert warm[(-1002, 10)].file_name == "c.pdf"
    assert warm[(-1002, 10)].size == 300
    assert warm[(-1001, 2)].text is not None and len(warm[(-1001, 2)].text) <= 3500


async def test_resolve_messages_chunks_large_chat_batches(db: Database) -> None:
    count = TelegramReader._BATCH_SIZE + 5
    msgs = {(-200, i): _tl_msg(-200, i, name=f"f{i}.bin", size=i) for i in range(1, count + 1)}
    client = _BatchClient(msgs)
    reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]

    resolved = await reader.resolve_messages([(-200, i) for i in range(1, count + 1)])
    assert len(resolved) == count
    assert len(client.calls) == 2
    assert isinstance(client.calls[0][1], list)
    assert len(client.calls[0][1]) == TelegramReader._BATCH_SIZE
    assert isinstance(client.calls[1][1], list)
    assert len(client.calls[1][1]) == 5


async def test_l2_invalidation_on_force_refresh_missing_stream_and_logout(
    db: Database, tmp_path: Path
) -> None:
    msgs = {
        (-300, 1): _tl_msg(-300, 1, name="alive.mp4", size=50),
        (-300, 2): _tl_msg(-300, 2, name="deleted.mp4", size=60),
        (-300, 3): _tl_msg(-300, 3, name="gone-on-download.mp4", size=70),
    }
    client = _BatchClient(msgs)
    reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]
    await reader.resolve_messages([(-300, 1), (-300, 2), (-300, 3)])

    # Delete msg 2 on Telegram; force_refresh evicts it from both L1 and L2.
    del client.messages[(-300, 2)]
    refreshed = await reader.resolve_messages([(-300, 1), (-300, 2)], force_refresh=True)
    assert set(refreshed) == {(-300, 1)}

    fresh_reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]
    client.calls.clear()
    assert await fresh_reader.resolve_message(-300, 2) is None
    assert len(client.calls) == 1  # not served from stale L2

    # Delete msg 3 on Telegram; stream_media / download_file returning None evicts L2.
    del client.messages[(-300, 3)]
    fresh_reader.clear_cache()
    assert await fresh_reader.stream_media(-300, 3) is None
    async with db.session() as session:
        assert await CachedMessageRepo(session).get(-300, 3) is None

    # Re-populate msg 3 in L2 and verify download_file returning None also evicts L2.
    async with db.write_session() as session:
        await CachedMessageRepo(session).upsert(
            CachedMessage(chat_id=-300, message_id=3, file_name="stale.mp4", size=70)
        )
    assert await fresh_reader.download_file(-300, 3, tmp_path / "x.mp4") is None
    async with db.session() as session:
        assert await CachedMessageRepo(session).get(-300, 3) is None

    # clear_persistent_cache wipes remaining L2 rows (logout hygiene).
    await fresh_reader.clear_persistent_cache()
    async with db.session() as session:
        assert await CachedMessageRepo(session).get(-300, 1) is None


async def test_resolve_messages_coalesces_concurrent_cold_requests(db: Database) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowBatchClient(_BatchClient):
        async def get_messages(self, *, entity: int, ids: int | list[int]) -> Any:
            started.set()
            await release.wait()
            return await super().get_messages(entity=entity, ids=ids)

    msgs = {
        (-400, 1): _tl_msg(-400, 1, name="one.mp4", size=100),
        (-400, 2): _tl_msg(-400, 2, name="two.mp4", size=200),
    }
    client = _SlowBatchClient(msgs)
    reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]

    t1 = asyncio.create_task(reader.resolve_messages([(-400, 1), (-400, 2)]))
    await started.wait()
    t2 = asyncio.create_task(reader.resolve_messages([(-400, 1), (-400, 2)]))
    await asyncio.sleep(0)
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)

    assert set(r1) == {(-400, 1), (-400, 2)}
    assert r2 == r1
    assert len(client.calls) == 1  # second caller reused L1 instead of firing duplicate RPC


async def test_resolve_messages_persists_completed_chats_on_mid_batch_error(db: Database) -> None:
    detached = _tl_msg(-500, 1, name="saved.mp4", size=123)
    detached.chat_id = None  # exercise fallback to queried chat_id

    class _FailingSecondChatClient(_BatchClient):
        async def get_messages(self, *, entity: int, ids: int | list[int]) -> Any:
            if entity == -501:
                raise TimeoutError("transient telegram timeout")
            return await super().get_messages(entity=entity, ids=ids)

    client = _FailingSecondChatClient({(-500, 1): detached})
    reader = TelegramReader(manager=_FakeManager(client), db=db)  # type: ignore[arg-type]

    with pytest.raises(TimeoutError):
        await reader.resolve_messages([(-500, 1), (-501, 2)])

    # Chat -500 was persisted to L2 despite chat -501 failing mid-batch.
    async with db.session() as session:
        row = await CachedMessageRepo(session).get(-500, 1)
        assert row is not None
        assert row.file_name == "saved.mp4"
        assert row.size == 123
