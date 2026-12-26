"""stream_media resilience: a transient download error reopens and resumes."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageMediaWebPage, WebPageEmpty

from corbula.telegram.client import FloodGate
from corbula.telegram.readers import TelegramReader

pytestmark = pytest.mark.asyncio


class _FlakyClient:
    """Fakes Telethon: first ``iter_download`` dies partway, the rest succeed."""

    def __init__(self, data: bytes, fail_after: int) -> None:
        self._data = data
        self._fail_after = fail_after
        self.opens = 0
        self._msg = SimpleNamespace(
            id=7,
            chat_id=-100,
            date=None,
            message="",
            pinned=False,
            media=None,
            file=SimpleNamespace(
                name="clip.bin", mime_type="application/octet-stream", size=len(data)
            ),
        )

    async def get_messages(self, entity: int, ids: int) -> SimpleNamespace:
        return self._msg

    def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
        self.opens += 1
        fail = self.opens == 1
        data = self._data

        async def _gen() -> AsyncIterator[bytes]:
            pos = offset
            sent = 0
            while pos < len(data):
                yield data[pos : pos + 7]
                pos += 7
                sent += 7
                if fail and sent >= self._fail_after:
                    raise ConnectionError("connection reset")

        return _gen()


class _FakeManager:
    def __init__(self, client: _FlakyClient) -> None:
        self._client = client
        self.flood_gate = FloodGate()

    async def get(self) -> _FlakyClient:
        return self._client


async def test_message_cache_stays_bounded() -> None:
    reader = TelegramReader(manager=object())  # type: ignore[arg-type]
    for i in range(TelegramReader._MSG_CACHE_MAX * 3):
        reader._cache_message((0, i), SimpleNamespace(id=i))  # type: ignore[arg-type]
    assert len(reader._msg_cache) <= TelegramReader._MSG_CACHE_MAX


async def test_transient_download_error_resumes_without_gaps() -> None:
    data = bytes(range(256)) * 2  # 512 bytes, below the 1 MiB part boundary
    client = _FlakyClient(data, fail_after=70)
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    media = await reader.stream_media(-100, 7)
    assert media is not None
    out = b"".join([chunk async for chunk in media.chunks(0)])

    assert out == data  # byte-exact despite the mid-stream failure
    assert client.opens == 2  # reopened once to resume


async def test_download_error_propagates_after_retries_exhausted() -> None:
    data = b"\x00" * 256

    class _AlwaysFails(_FlakyClient):
        def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
            self.opens += 1

            async def _gen() -> AsyncIterator[bytes]:
                yield data[offset : offset + 7]
                raise ConnectionError("dead link")

            return _gen()

    client = _AlwaysFails(data, fail_after=0)
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    media = await reader.stream_media(-100, 7)
    assert media is not None
    with pytest.raises(ConnectionError, match="dead link"):
        async for _chunk in media.chunks(0):
            pass
    assert client.opens == 4  # initial open + 3 retries


async def test_deterministic_error_is_not_retried() -> None:
    data = b"\x00" * 256

    class _Bug(_FlakyClient):
        def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
            self.opens += 1

            async def _gen() -> AsyncIterator[bytes]:
                yield data[offset : offset + 7]
                raise ValueError("programming error")

            return _gen()

    client = _Bug(data, fail_after=0)
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    media = await reader.stream_media(-100, 7)
    assert media is not None
    with pytest.raises(ValueError, match="programming error"):
        async for _chunk in media.chunks(0):
            pass
    assert client.opens == 1  # surfaced at once, not retried


async def test_flood_gate_holds_then_releases() -> None:
    gate = FloodGate()
    gate.note(0.05)

    start = time.monotonic()
    await gate.wait()
    assert time.monotonic() - start >= 0.04  # held for the noted window

    start = time.monotonic()
    await gate.wait()
    assert time.monotonic() - start < 0.02  # window passed → returns at once


async def test_webpage_media_is_not_streamable() -> None:
    client = _FlakyClient(b"x" * 16, fail_after=0)
    client._msg.media = MessageMediaWebPage(WebPageEmpty(id=0))  # link preview
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    assert await reader.stream_media(-100, 7) is None  # 404, not a TypeError


async def test_stream_media_refreshes_expired_file_reference_once() -> None:
    from telethon.errors import FileReferenceExpiredError

    data = bytes(range(64)) * 4

    class _RefClient(_FlakyClient):
        def __init__(self) -> None:
            super().__init__(data, fail_after=21)
            self.fetches = 0

        async def get_messages(self, entity: int, ids: int) -> SimpleNamespace:
            self.fetches += 1
            return SimpleNamespace(
                id=7,
                chat_id=-100,
                date=None,
                message="",
                pinned=False,
                media=None,
                file=SimpleNamespace(
                    name="clip.bin",
                    mime_type="application/octet-stream",
                    size=len(data),
                    ref=self.fetches,
                ),
            )

        def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
            self.opens += 1
            ref = getattr(msg.file, "ref", 1)  # type: ignore[attr-defined]

            async def _gen() -> AsyncIterator[bytes]:
                pos = offset
                sent = 0
                while pos < len(data):
                    yield data[pos : pos + 7]
                    pos += 7
                    sent += 7
                    if ref == 1 and sent >= self._fail_after:
                        raise FileReferenceExpiredError(request=None)

            return _gen()

    client = _RefClient()
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    media = await reader.stream_media(-100, 7)
    assert media is not None
    out = b"".join([chunk async for chunk in media.chunks(0)])
    assert out == data
    assert client.fetches == 2  # initial fetch + 1 refresh bypassing _msg_cache
    assert client.opens == 2

    # Persistent FileReferenceExpiredError propagates after one refresh (no infinite loop).
    class _AlwaysExpired(_RefClient):
        def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
            self.opens += 1

            async def _gen() -> AsyncIterator[bytes]:
                if False:
                    yield b""
                raise FileReferenceExpiredError(request=None)

            return _gen()

    bad_client = _AlwaysExpired()
    bad_reader = TelegramReader(manager=_FakeManager(bad_client))  # type: ignore[arg-type]
    bad_media = await bad_reader.stream_media(-100, 7)
    assert bad_media is not None
    with pytest.raises(FileReferenceExpiredError):
        async for _chunk in bad_media.chunks(0):
            pass
    assert bad_client.fetches == 2
    assert bad_client.opens == 2


async def test_stream_media_aborts_fast_on_long_flood_wait() -> None:
    from telethon.errors import FloodWaitError

    class _FloodClient(_FlakyClient):
        def iter_download(self, msg: object, offset: int = 0) -> AsyncIterator[bytes]:
            self.opens += 1

            async def _gen() -> AsyncIterator[bytes]:
                if False:
                    yield b""
                raise FloodWaitError(request=None, capture=120)

            return _gen()

    client = _FloodClient(b"x" * 32, fail_after=0)
    mgr = _FakeManager(client)
    reader = TelegramReader(manager=mgr)  # type: ignore[arg-type]

    media = await reader.stream_media(-100, 7)
    assert media is not None
    with pytest.raises(FloodWaitError):
        async for _chunk in media.chunks(0):
            pass
    assert client.opens == 1
    assert mgr.flood_gate._until > time.monotonic() + 60


async def test_sync_segment_scans_use_document_filter_and_flood_gate() -> None:
    from telethon.errors import FloodWaitError
    from telethon.tl.types import InputMessagesFilterDocument

    seen_filters: list[object] = []

    class _SyncClient:
        async def get_me(self) -> SimpleNamespace:
            return SimpleNamespace(id=77, username="me")

        def iter_messages(self, **kwargs: object) -> AsyncIterator[SimpleNamespace]:
            seen_filters.append(kwargs.get("filter"))

            async def _gen() -> AsyncIterator[SimpleNamespace]:
                yield SimpleNamespace(
                    id=5,
                    file=SimpleNamespace(name=".corbula-sync-1.json"),
                )

            return _gen()

    mgr = _FakeManager(_SyncClient())  # type: ignore[arg-type]
    reader = TelegramReader(manager=mgr)  # type: ignore[arg-type]

    segs = await reader.list_sync_segments()
    count = await reader.count_sync_segments()
    assert len(segs) == 1
    assert count == 1
    assert len(seen_filters) == 2
    assert all(isinstance(f, InputMessagesFilterDocument) for f in seen_filters)

    class _FloodMeClient:
        async def get_me(self) -> SimpleNamespace:
            raise FloodWaitError(request=None, capture=5)

    mgr2 = _FakeManager(_FloodMeClient())  # type: ignore[arg-type]
    reader2 = TelegramReader(manager=mgr2)  # type: ignore[arg-type]
    with pytest.raises(FloodWaitError):
        await reader2.get_saved_messages()
    assert mgr2.flood_gate._until > time.monotonic()
