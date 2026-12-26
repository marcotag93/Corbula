"""StorageService usage computation tests (mocked folders + reader)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from corbula.services.storage_service import StorageService

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True)
class _Folder:
    id: int


@dataclass(frozen=True)
class _Item:
    chat_id: int
    message_id: int


@dataclass(frozen=True)
class _Msg:
    size: int | None


class _FakeFolders:
    def __init__(self, items_by_folder: dict[int, list[_Item]]) -> None:
        self._items = items_by_folder

    async def list_folders(self) -> list[_Folder]:
        return [_Folder(fid) for fid in self._items]

    async def list_items(self, folder_id: int) -> list[_Item]:
        return self._items.get(folder_id, [])


class _FakeReader:
    def __init__(self, sizes: dict[tuple[int, int], int | None]) -> None:
        self._sizes = sizes
        self.resolved: list[tuple[int, int]] = []

    async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
        self.resolved.append((chat_id, message_id))
        if (chat_id, message_id) not in self._sizes:
            return None
        return _Msg(self._sizes[(chat_id, message_id)])


class _FakeSettings:
    def __init__(self, limit: int) -> None:
        self._limit = limit

    async def get_storage_limit(self) -> int:
        return self._limit


def _service(items, sizes, limit) -> StorageService:  # type: ignore[no-untyped-def]
    return StorageService(
        folders=_FakeFolders(items),  # type: ignore[arg-type]
        reader=_FakeReader(sizes),  # type: ignore[arg-type]
        settings=_FakeSettings(limit),  # type: ignore[arg-type]
    )


async def test_usage_sums_distinct_messages() -> None:
    # Same message linked in two folders must count once.
    gib = 1024**3
    items = {1: [_Item(10, 1), _Item(10, 2)], 2: [_Item(10, 1)]}
    sizes = {(10, 1): 100 * gib, (10, 2): 50 * gib}
    limit = 1000 * gib
    view = await _service(items, sizes, limit=limit).usage()
    assert view.used_bytes == 150 * gib
    assert view.limit_bytes == limit
    assert view.free_bytes == 850 * gib
    assert view.low is False
    assert view.over is False


async def test_usage_ignores_missing_and_null_sizes() -> None:
    items = {1: [_Item(10, 1), _Item(10, 2), _Item(10, 3)]}
    sizes = {(10, 1): 100, (10, 2): None}  # (10, 3) deleted -> resolve None
    view = await _service(items, sizes, limit=1000).usage()
    assert view.used_bytes == 100


async def test_usage_low_and_over_flags() -> None:
    gib = 1024**3
    items = {1: [_Item(10, 1)]}
    # 95 GiB used against a 100 GiB limit -> 5 GiB free (< 10 GiB) -> low.
    view = await _service(items, {(10, 1): 95 * gib}, limit=100 * gib).usage()
    assert view.low is True
    assert view.over is False

    over = await _service(items, {(10, 1): 100 * gib}, limit=100 * gib).usage()
    assert over.over is True
    assert over.free_bytes == 0


async def test_usage_unlimited_when_limit_zero() -> None:
    items = {1: [_Item(10, 1)]}
    view = await _service(items, {(10, 1): 500}, limit=0).usage()
    assert view.limit_bytes == 0
    assert view.free_bytes is None
    assert view.low is False
    assert view.over is False


async def test_usage_ttl_cache_avoids_rescan() -> None:
    items = {1: [_Item(10, 1)]}
    reader = _FakeReader({(10, 1): 100})
    service = StorageService(
        folders=_FakeFolders(items),  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
        settings=_FakeSettings(1000),  # type: ignore[arg-type]
    )
    await service.usage()
    await service.usage()
    assert reader.resolved == [(10, 1)]  # second call served from cache


async def test_usage_invalidates_on_revision_bump_and_serializes_concurrent_scans() -> None:
    import asyncio

    from corbula.services import revision

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowReader(_FakeReader):
        async def resolve_message(self, chat_id: int, message_id: int) -> _Msg | None:
            started.set()
            await release.wait()
            return await super().resolve_message(chat_id, message_id)

    items = {1: [_Item(10, 1)]}
    reader = _SlowReader({(10, 1): 100})
    service = StorageService(
        folders=_FakeFolders(items),  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
        settings=_FakeSettings(1000),  # type: ignore[arg-type]
    )

    t1 = asyncio.create_task(service.usage())
    await started.wait()
    t2 = asyncio.create_task(service.usage())
    await asyncio.sleep(0)
    release.set()
    v1, v2 = await asyncio.gather(t1, t2)
    assert v1.used_bytes == 100 and v2.used_bytes == 100
    assert reader.resolved == [(10, 1)]  # single-flight deduped concurrent scans

    revision.bump()
    await service.usage()
    assert reader.resolved == [(10, 1), (10, 1)]  # revision bump invalidated cache


async def test_usage_uses_batched_resolve_messages() -> None:
    class _BatchReader:
        def __init__(self, sizes: dict[tuple[int, int], int | None]) -> None:
            self._sizes = sizes
            self.batches: list[list[tuple[int, int]]] = []

        async def resolve_messages(
            self, refs: list[tuple[int, int]]
        ) -> dict[tuple[int, int], _Msg]:
            self.batches.append(list(refs))
            return {k: _Msg(self._sizes[k]) for k in refs if k in self._sizes}

    items = {1: [_Item(10, 1), _Item(10, 2)], 2: [_Item(10, 1)]}
    reader = _BatchReader({(10, 1): 250, (10, 2): 750})
    service = StorageService(
        folders=_FakeFolders(items),  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
        settings=_FakeSettings(2000),  # type: ignore[arg-type]
    )
    view = await service.usage()
    assert view.used_bytes == 1000
    assert len(reader.batches) == 1
    assert set(reader.batches[0]) == {(10, 1), (10, 2)}
