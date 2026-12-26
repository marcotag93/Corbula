"""Library-wide search over bookmarked items (mocked folders + reader)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from corbula.services.browse_service import BrowseService
from corbula.telegram.readers import MessageInfo

pytestmark = pytest.mark.asyncio


@dataclass(frozen=True)
class _Folder:
    id: int


@dataclass(frozen=True)
class _Item:
    chat_id: int
    message_id: int


def _msg(chat_id: int, message_id: int, name: str, mime: str, size: int, date: str) -> MessageInfo:
    return MessageInfo(
        chat_id=chat_id,
        message_id=message_id,
        date_iso=date,
        text=None,
        file_name=name,
        mime_type=mime,
        size=size,
        has_thumb=False,
        is_pinned=False,
    )


class _FakeFolders:
    def __init__(self, items_by_folder: dict[int, list[_Item]]) -> None:
        self._items = items_by_folder

    async def list_folders(self) -> list[_Folder]:
        return [_Folder(fid) for fid in self._items]

    async def list_items(self, folder_id: int) -> list[_Item]:
        return self._items.get(folder_id, [])


class _FakeReader:
    def __init__(self, msgs: dict[tuple[int, int], MessageInfo]) -> None:
        self._msgs = msgs
        self.resolved: list[tuple[int, int]] = []

    async def resolve_message(self, chat_id: int, message_id: int) -> MessageInfo | None:
        self.resolved.append((chat_id, message_id))
        return self._msgs.get((chat_id, message_id))


def _service(items, msgs) -> BrowseService:  # type: ignore[no-untyped-def]
    return BrowseService(
        reader=_FakeReader(msgs),  # type: ignore[arg-type]
        folders=_FakeFolders(items),  # type: ignore[arg-type]
    )


async def test_search_by_name_substring() -> None:
    items = {1: [_Item(10, 1), _Item(10, 2)]}
    msgs = {
        (10, 1): _msg(10, 1, "holiday.mp4", "video/mp4", 100, "2026-01-02"),
        (10, 2): _msg(10, 2, "invoice.pdf", "application/pdf", 50, "2026-01-01"),
    }
    hits = await _service(items, msgs).search_library(query="holiday")
    assert [h.message.message_id for h in hits] == [1]
    assert hits[0].folder_ids == [1]


async def test_search_distinct_ref_collects_all_folders() -> None:
    # Same message linked in two folders -> one hit carrying both folder ids.
    items = {1: [_Item(10, 1)], 2: [_Item(10, 1)]}
    msgs = {(10, 1): _msg(10, 1, "a.mp4", "video/mp4", 1, "2026-01-01")}
    hits = await _service(items, msgs).search_library(query="a")
    assert len(hits) == 1
    assert sorted(hits[0].folder_ids) == [1, 2]


async def test_search_filters_by_kind_and_size() -> None:
    items = {1: [_Item(10, 1), _Item(10, 2), _Item(10, 3)]}
    msgs = {
        (10, 1): _msg(10, 1, "a.mp4", "video/mp4", 500, "2026-01-03"),
        (10, 2): _msg(10, 2, "b.jpg", "image/jpeg", 10, "2026-01-02"),
        (10, 3): _msg(10, 3, "c.mp4", "video/mp4", 50, "2026-01-01"),
    }
    svc = _service(items, msgs)
    videos = await svc.search_library(kinds=["video"])
    assert {h.message.message_id for h in videos} == {1, 3}
    big = await svc.search_library(min_size=100)
    assert {h.message.message_id for h in big} == {1}


async def test_search_sorts_newest_first_and_skips_missing() -> None:
    items = {1: [_Item(10, 1), _Item(10, 2), _Item(10, 9)]}
    msgs = {
        (10, 1): _msg(10, 1, "old.mp4", "video/mp4", 1, "2026-01-01"),
        (10, 2): _msg(10, 2, "new.mp4", "video/mp4", 1, "2026-02-01"),
        # (10, 9) resolves to None (deleted) -> dropped.
    }
    hits = await _service(items, msgs).search_library()
    assert [h.message.message_id for h in hits] == [2, 1]


async def test_search_library_caches_resolution() -> None:
    items = {1: [_Item(10, 1)]}
    msgs = {(10, 1): _msg(10, 1, "a.mp4", "video/mp4", 1, "2026-01-01")}
    reader = _FakeReader(msgs)
    svc = BrowseService(reader=reader, folders=_FakeFolders(items))  # type: ignore[arg-type]
    await svc.search_library(query="a")
    await svc.search_library(query="x")
    assert reader.resolved == [(10, 1)]  # second search served from the TTL cache


async def test_search_library_single_flight_and_revision_invalidation() -> None:
    import asyncio

    from corbula.services import revision

    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowReader(_FakeReader):
        async def resolve_message(self, chat_id: int, message_id: int) -> MessageInfo | None:
            started.set()
            await release.wait()
            return await super().resolve_message(chat_id, message_id)

    items = {1: [_Item(10, 1)]}
    msgs = {(10, 1): _msg(10, 1, "a.mp4", "video/mp4", 1, "2026-01-01")}
    reader = _SlowReader(msgs)
    svc = BrowseService(reader=reader, folders=_FakeFolders(items))  # type: ignore[arg-type]

    t1 = asyncio.create_task(svc.search_library(query="a"))
    await started.wait()
    t2 = asyncio.create_task(svc.search_library(query="a"))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(t1, t2)
    assert reader.resolved == [(10, 1)]  # concurrent calls share one scan

    revision.bump()
    await svc.search_library(query="a")
    assert reader.resolved == [(10, 1), (10, 1)]  # revision bump invalidated cache


async def test_dependency_singletons_share_one_reader() -> None:
    from corbula.api import dependencies as deps

    deps.get_reader.cache_clear()
    deps.get_folder_service.cache_clear()
    deps.get_browse_service.cache_clear()
    deps.get_storage_service.cache_clear()
    deps.get_mount_service.cache_clear()

    reader = deps.get_reader()
    folders = deps.get_folder_service()
    storage = deps.get_storage_service()
    browse = deps.get_browse_service()
    mount = deps.get_mount_service()

    assert browse._reader is reader
    assert browse._folders is folders
    assert storage._reader is reader
    assert storage._folders is folders
    assert mount._reader is reader
    assert mount._folders is folders
    assert mount._storage is storage
    assert reader._db is not None


async def test_browse_service_uses_batched_resolve_messages_and_folder_stats() -> None:
    class _BatchReader:
        def __init__(self, msgs: dict[tuple[int, int], MessageInfo]) -> None:
            self._msgs = msgs
            self.batch_calls: list[tuple[list[tuple[int, int]], bool]] = []

        async def resolve_messages(
            self, refs: list[tuple[int, int]], *, force_refresh: bool = False
        ) -> dict[tuple[int, int], MessageInfo]:
            self.batch_calls.append((list(refs), force_refresh))
            return {k: self._msgs[k] for k in refs if k in self._msgs}

    items = {
        1: [_Item(10, 1), _Item(10, 2)],
        2: [_Item(10, 1), _Item(10, 99)],  # 99 is missing
        3: [],
    }
    msgs = {
        (10, 1): _msg(10, 1, "a.mp4", "video/mp4", 400, "2026-01-02"),
        (10, 2): _msg(10, 2, "b.pdf", "application/pdf", 100, "2026-01-01"),
    }
    reader = _BatchReader(msgs)
    svc = BrowseService(reader=reader, folders=_FakeFolders(items))  # type: ignore[arg-type]

    stats = await svc.folder_stats()
    assert [(s.folder_id, s.count, s.bytes) for s in stats] == [
        (1, 2, 500),
        (2, 1, 400),
        (3, 0, 0),
    ]
    assert len(reader.batch_calls) == 1
    assert reader.batch_calls[0][1] is False

    listing = await svc.list_folder_contents(1, force_refresh=True)
    assert [m.message_id for m in listing.items] == [1, 2]
    assert reader.batch_calls[-1] == ([(10, 1), (10, 2)], True)


async def test_folder_stats_warms_search_index_with_zero_extra_calls() -> None:
    class _BatchReader:
        def __init__(self, msgs: dict[tuple[int, int], MessageInfo]) -> None:
            self._msgs = msgs
            self.calls = 0

        async def resolve_messages(
            self, refs: list[tuple[int, int]], *, force_refresh: bool = False
        ) -> dict[tuple[int, int], MessageInfo]:
            self.calls += 1
            return {k: self._msgs[k] for k in refs if k in self._msgs}

    items = {1: [_Item(10, 1)]}
    msgs = {(10, 1): _msg(10, 1, "Dune.2024.mkv", "video/x-matroska", 900, "2026-01-01")}
    reader = _BatchReader(msgs)
    svc = BrowseService(reader=reader, folders=_FakeFolders(items))  # type: ignore[arg-type]

    stats = await svc.folder_stats()
    assert stats[0].bytes == 900
    assert reader.calls == 1

    # Search immediately reuses the warmed RAM snapshot with zero extra RPC/DB calls.
    hits = await svc.search_library(query="dune 2024")
    assert [h.message.message_id for h in hits] == [1]
    assert reader.calls == 1


async def test_search_multi_word_accents_folder_path_and_relevance_ranking() -> None:
    @dataclass(frozen=True)
    class _NamedFolder:
        id: int
        parent_id: int | None
        name: str

    class _NamedFolders:
        def __init__(
            self, folders: list[_NamedFolder], items_by_folder: dict[int, list[_Item]]
        ) -> None:
            self._folders = folders
            self._items = items_by_folder

        async def list_folders(self) -> list[_NamedFolder]:
            return self._folders

        async def list_items(self, folder_id: int) -> list[_Item]:
            return self._items.get(folder_id, [])

    folders = [
        _NamedFolder(1, None, "Cinema"),
        _NamedFolder(2, 1, "Sci-Fi"),
        _NamedFolder(3, None, "Ricette"),
    ]
    items = {
        2: [_Item(10, 1), _Item(10, 2), _Item(10, 3)],
        3: [_Item(10, 4)],
    }
    msgs = {
        (10, 1): _msg(10, 1, "the_dune_making_of.mkv", "video/x-matroska", 10, "2026-03-01"),
        (10, 2): _msg(10, 2, "Dune.Part.Two.2024.1080p.mkv", "video/x-matroska", 20, "2026-01-01"),
        (10, 3): MessageInfo(
            chat_id=10,
            message_id=3,
            date_iso="2026-04-01",
            text="Recensione Dune capolavoro",
            file_name="notes.pdf",
            mime_type="application/pdf",
            size=5,
            has_thumb=False,
            is_pinned=False,
        ),
        (10, 4): _msg(10, 4, "Caffè_Espresso_2025.pdf", "application/pdf", 5, "2026-02-01"),
    }
    svc = BrowseService(
        reader=_FakeReader(msgs),  # type: ignore[arg-type]
        folders=_NamedFolders(folders, items),  # type: ignore[arg-type]
    )

    # Multi-word search across punctuation separators.
    assert [h.message.message_id for h in await svc.search_library(query="dune 2024")] == [2]

    # Relevance ranking: filename prefix (2) > filename substring (1) > caption-only (3).
    assert [h.message.message_id for h in await svc.search_library(query="dune")] == [2, 1, 3]

    # Ancestor + subfolder path matching.
    assert {h.message.message_id for h in await svc.search_library(query="cinema sci-fi")} == {
        1,
        2,
        3,
    }
    assert [h.message.message_id for h in await svc.search_library(query="cinema 2024")] == [2]

    # Accent-insensitive matching.
    assert [h.message.message_id for h in await svc.search_library(query="caffe 2025")] == [4]


async def test_clear_cache_during_inflight_snapshot_prevents_stale_repopulation() -> None:
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    class _SwappingReader:
        def __init__(self) -> None:
            self.call = 0

        def clear_cache(self) -> None:
            return None

        async def resolve_messages(
            self, refs: list[tuple[int, int]], *, force_refresh: bool = False
        ) -> dict[tuple[int, int], MessageInfo]:
            self.call += 1
            if self.call == 1:
                started.set()
                await release.wait()
                return {
                    (10, 1): _msg(10, 1, "account_a.mp4", "video/mp4", 10, "2026-01-01"),
                }
            return {
                (10, 1): _msg(10, 1, "account_b.mp4", "video/mp4", 20, "2026-01-02"),
            }

    reader = _SwappingReader()
    svc = BrowseService(
        reader=reader,  # type: ignore[arg-type]
        folders=_FakeFolders({1: [_Item(10, 1)]}),  # type: ignore[arg-type]
    )

    first_task = asyncio.create_task(svc.search_library(query="account"))
    await started.wait()
    # Simulates logout clearing caches while the snapshot scan is still awaiting Telegram.
    svc.clear_cache()
    release.set()
    first_hits = await first_task
    assert [h.message.file_name for h in first_hits] == ["account_a.mp4"]

    # Next query must NOT see the stale pre-logout snapshot cached under the old revision.
    second_hits = await svc.search_library(query="account")
    assert [h.message.file_name for h in second_hits] == ["account_b.mp4"]
    assert reader.call == 2


async def test_search_handles_cycles_duplicate_refs_missing_date_and_bounds() -> None:
    @dataclass(frozen=True)
    class _CyclicFolder:
        id: int
        parent_id: int | None
        name: str

    class _CyclicFolders:
        async def list_folders(self) -> list[_CyclicFolder]:
            return [
                _CyclicFolder(1, 2, "Alpha"),
                _CyclicFolder(2, 1, "Beta"),
            ]

        async def list_items(self, folder_id: int) -> list[_Item]:
            if folder_id == 1:
                # Duplicate ref inside the same folder must be deduplicated.
                return [_Item(10, 1), _Item(10, 1)]
            return [_Item(10, 2)]

    msgs = {
        (10, 1): MessageInfo(
            chat_id=10,
            message_id=1,
            date_iso=None,  # type: ignore[arg-type]
            text=None,
            file_name="no_date.mp4",
            mime_type="video/mp4",
            size=100,
            has_thumb=False,
            is_pinned=False,
        ),
        (10, 2): _msg(10, 2, "dated.mp4", "video/mp4", 200, "2026-02-01"),
    }
    svc = BrowseService(
        reader=_FakeReader(msgs),  # type: ignore[arg-type]
        folders=_CyclicFolders(),  # type: ignore[arg-type]
    )

    stats = {s.folder_id: (s.count, s.bytes) for s in await svc.folder_stats()}
    assert stats == {1: (1, 100), 2: (1, 200)}

    hits = await svc.search_library(query="alpha")
    assert [h.message.message_id for h in hits] == [2, 1]
    assert hits[1].folder_ids == [1]

    # Boundary guards: inverted size bounds, zero limit, and blank kind filter.
    assert await svc.search_library(min_size=500, max_size=100) == []
    assert await svc.search_library(limit=0) == []
    assert len(await svc.search_library(kinds=["", "  "])) == 2
