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
