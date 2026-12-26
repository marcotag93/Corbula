"""list_dialogs caches the iter_dialogs scan for a short TTL."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from corbula.telegram.client import FloodGate
from corbula.telegram.readers import TelegramReader

pytestmark = pytest.mark.asyncio


def _owned_channel(chat_id: int) -> SimpleNamespace:
    entity = SimpleNamespace(creator=True, username="chan", is_self=False)
    return SimpleNamespace(
        id=chat_id,
        name="Channel",
        is_channel=True,
        is_group=False,
        is_user=False,
        unread_count=0,
        entity=entity,
    )


class _DialogClient:
    def __init__(self) -> None:
        self.scans = 0

    def iter_dialogs(self, limit: int) -> AsyncIterator[SimpleNamespace]:
        self.scans += 1

        async def _gen() -> AsyncIterator[SimpleNamespace]:
            yield _owned_channel(-100)

        return _gen()


class _FakeManager:
    def __init__(self, client: _DialogClient) -> None:
        self._client = client
        self.flood_gate = FloodGate()

    async def get(self) -> _DialogClient:
        return self._client


async def test_dialogs_served_from_cache_within_ttl() -> None:
    client = _DialogClient()
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    first = await reader.list_dialogs()
    second = await reader.list_dialogs()

    assert client.scans == 1  # second call hit the cache
    assert [d.chat_id for d in first] == [d.chat_id for d in second] == [-100]


async def test_force_refresh_and_invalidate_rescan() -> None:
    client = _DialogClient()
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    await reader.list_dialogs()
    await reader.list_dialogs(force_refresh=True)
    assert client.scans == 2

    reader.invalidate_dialogs()
    await reader.list_dialogs()
    assert client.scans == 3


async def test_cached_list_is_isolated_from_mutation() -> None:
    client = _DialogClient()
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    out = await reader.list_dialogs()
    out.clear()  # caller mutating the result must not poison the cache

    again = await reader.list_dialogs()
    assert client.scans == 1
    assert [d.chat_id for d in again] == [-100]
