"""Channel message paging: media-only collection, offset progression, search."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageMediaWebPage, WebPageEmpty

from corbula.telegram.client import FloodGate
from corbula.telegram.readers import TelegramReader

pytestmark = pytest.mark.asyncio


def _msg(msg_id: int, *, media: bool, text: str = "", webpage: bool = False) -> SimpleNamespace:
    file = SimpleNamespace(
        name=f"{msg_id}.bin", mime_type="application/octet-stream", size=1, media=None
    )
    media_obj = MessageMediaWebPage(WebPageEmpty(id=0)) if webpage else None
    return SimpleNamespace(
        id=msg_id,
        chat_id=-100,
        date=None,
        message=text,
        pinned=False,
        media=media_obj,
        file=file if (media or webpage) else None,
    )


class _FakeClient:
    def __init__(self, messages: list[SimpleNamespace]) -> None:
        # Newest first, as Telethon yields.
        self._messages = sorted(messages, key=lambda m: m.id, reverse=True)

    def iter_messages(
        self, entity: int, offset_id: int = 0, limit: int = 0, search: str | None = None
    ) -> AsyncIterator[SimpleNamespace]:
        pool = [m for m in self._messages if offset_id == 0 or m.id < offset_id]
        if search:
            pool = [m for m in pool if search.lower() in (m.message or "").lower()]

        async def _gen() -> AsyncIterator[SimpleNamespace]:
            for m in pool[:limit]:
                yield m

        return _gen()


class _FakeManager:
    def __init__(self, client: _FakeClient) -> None:
        self._client = client
        self.flood_gate = FloodGate()

    async def get(self) -> _FakeClient:
        return self._client


def _reader(messages: list[SimpleNamespace]) -> TelegramReader:
    return TelegramReader(manager=_FakeManager(_FakeClient(messages)))  # type: ignore[arg-type]


async def test_page_collects_only_media_up_to_limit() -> None:
    # Interleave media and text so the raw window holds more than `limit` media.
    messages = [_msg(i, media=(i % 2 == 0), text="hi") for i in range(1, 41)]
    reader = _reader(messages)

    page = await reader.list_chat_page(chat_id=-100, limit=5)

    assert len(page.items) == 5
    assert all(m.file_name for m in page.items)
    assert page.next_offset_id > 0  # more remains


async def test_offset_continues_without_gaps() -> None:
    messages = [_msg(i, media=True) for i in range(1, 13)]
    reader = _reader(messages)

    first = await reader.list_chat_page(chat_id=-100, limit=5)
    second = await reader.list_chat_page(chat_id=-100, offset_id=first.next_offset_id, limit=5)

    ids = [m.message_id for m in (*first.items, *second.items)]
    assert ids == list(range(12, 2, -1))  # 12..3, descending, no repeats


async def test_exhausted_channel_reports_zero_offset() -> None:
    messages = [_msg(i, media=True) for i in range(1, 4)]
    reader = _reader(messages)

    page = await reader.list_chat_page(chat_id=-100, limit=50)

    assert len(page.items) == 3
    assert page.next_offset_id == 0


async def test_webpage_previews_are_excluded() -> None:
    # Link-preview posts carry a file but aren't streamable uploaded media —
    # they must be skipped like text posts.
    messages = [
        _msg(1, media=True),
        _msg(2, media=False, webpage=True, text="https://example.com"),
        _msg(3, media=True),
    ]
    reader = _reader(messages)

    page = await reader.list_chat_page(chat_id=-100, limit=50)

    assert sorted(m.message_id for m in page.items) == [1, 3]


async def test_search_filters_server_side() -> None:
    messages = [
        _msg(1, media=True, text="holiday"),
        _msg(2, media=True, text="invoice"),
        _msg(3, media=True, text="holiday recap"),
    ]
    reader = _reader(messages)

    page = await reader.list_chat_page(chat_id=-100, limit=50, search="holiday")

    assert sorted(m.message_id for m in page.items) == [1, 3]
    assert page.next_offset_id == 0
