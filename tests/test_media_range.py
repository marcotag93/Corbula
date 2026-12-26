"""Range parsing and byte-trimming for the /media streaming endpoint."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import pytest

from corbula.api.v1 import media
from corbula.api.v1.media import (
    _cancel_producers,
    _client_aware_stream,
    _parse_range,
    _ranged,
    _RangeNotSatisfiableError,
    reset_streams,
    streams_active,
)


async def _gen(chunks: list[bytes]) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def test_parse_range_open_ended() -> None:
    assert _parse_range("bytes=0-", 1000) == (0, 999)


def test_parse_range_explicit() -> None:
    assert _parse_range("bytes=200-499", 1000) == (200, 499)


def test_parse_range_suffix() -> None:
    assert _parse_range("bytes=-100", 1000) == (900, 999)


def test_parse_range_clamps_end() -> None:
    assert _parse_range("bytes=500-100000", 1000) == (500, 999)


@pytest.mark.parametrize(
    "header",
    [None, "", "bytes=abc", "bytes=-", "bytes=600-500"],
)
def test_parse_range_rejects_malformed(header: str | None) -> None:
    assert _parse_range(header, 1000) is None


@pytest.mark.parametrize(
    ("header", "size"),
    [("bytes=2000-3000", 1000), ("bytes=1000-", 1000), ("bytes=-0", 1000), ("bytes=0-1", 0)],
)
def test_parse_range_unsatisfiable_raises(header: str, size: int) -> None:
    with pytest.raises(_RangeNotSatisfiableError):
        _parse_range(header, size)


def test_parse_range_unknown_size() -> None:
    assert _parse_range("bytes=0-", None) is None


@pytest.mark.asyncio
async def test_ranged_skips_and_limits() -> None:
    # Source yields 0..29 across 3 chunks; request bytes 5..14 (skip=5, len=10).
    source = _gen([bytes(range(10)), bytes(range(10, 20)), bytes(range(20, 30))])
    out = b"".join([c async for c in _ranged(source, skip=5, length=10)])
    assert out == bytes(range(5, 15))


@pytest.mark.asyncio
async def test_ranged_stops_early_and_closes() -> None:
    closed = False

    async def src() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            for _ in range(1000):
                yield b"\x00" * 4
        finally:
            closed = True

    out = b"".join([c async for c in _ranged(src(), skip=0, length=6)])
    assert out == b"\x00" * 6
    assert closed is True


@pytest.mark.asyncio
async def test_client_aware_stream_passes_through_and_closes() -> None:
    closed = False

    async def src() -> AsyncIterator[bytes]:
        nonlocal closed
        try:
            for i in range(3):
                yield bytes([i])
        finally:
            closed = True

    out = [c async for c in _client_aware_stream(src())]
    assert out == [b"\x00", b"\x01", b"\x02"]
    assert closed is True


@pytest.mark.asyncio
async def test_client_aware_stream_reraises_source_error() -> None:
    # A source that dies mid-stream must abort the response (so the real error
    # surfaces) rather than end short and trip uvicorn's Content-Length check.
    async def src() -> AsyncIterator[bytes]:
        yield b"a"
        raise RuntimeError("download died")

    received: list[bytes] = []
    with pytest.raises(RuntimeError, match="download died"):
        async for chunk in _client_aware_stream(src()):
            received.append(chunk)
    assert received == [b"a"]  # buffered bytes still delivered before the abort


@pytest.mark.asyncio
async def test_client_aware_stream_aborts_when_source_ends_short() -> None:
    # A source that ends cleanly but short of the declared length must abort,
    # not finalise a body that under-runs Content-Length.
    async def src() -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd"

    received: list[bytes] = []
    with pytest.raises(RuntimeError, match="ended early"):
        async for chunk in _client_aware_stream(src(), expected=10):
            received.append(chunk)
    assert received == [b"ab", b"cd"]


@pytest.mark.asyncio
async def test_client_aware_stream_full_length_completes() -> None:
    async def src() -> AsyncIterator[bytes]:
        yield b"ab"
        yield b"cd"

    out = [c async for c in _client_aware_stream(src(), expected=4)]
    assert out == [b"ab", b"cd"]


@pytest.mark.asyncio
async def test_client_aware_stream_aborts_and_closes_on_reset() -> None:
    media._active_producers.clear()
    closed = asyncio.Event()

    async def src() -> AsyncIterator[bytes]:
        try:
            while True:
                yield b"x"
                await asyncio.sleep(0.01)
        finally:
            closed.set()

    stream = _client_aware_stream(src())
    assert await stream.__anext__() == b"x"  # one chunk delivered, producer live

    await reset_streams()  # server-side teardown (viewer close / VLC handoff)

    # The body must raise rather than end short under a declared Content-Length.
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in stream:
            pass
    await asyncio.wait_for(closed.wait(), timeout=1)  # source closed, not leaked


def test_streams_active_idle_when_no_producers_and_no_recent_delivery() -> None:
    media._active_producers.clear()
    media._last_chunk_at = 0.0
    assert streams_active() is False


def test_streams_active_counts_open_producer() -> None:
    # An open producer (a live connection, e.g. a back-pressured in-app stream)
    # counts as active even with no recent delivery.
    media._active_producers.clear()
    media._last_chunk_at = 0.0

    async def forever() -> None:
        await asyncio.sleep(100)

    async def run() -> None:
        task = asyncio.create_task(forever())
        media._active_producers.add(task)
        task.add_done_callback(media._active_producers.discard)
        try:
            assert streams_active() is True
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run())


def test_streams_active_counts_recent_delivery_without_producer() -> None:
    # VLC pulls a burst then closes the connection (no producer) but is still
    # playing/refilling — recent delivery within the window keeps it active.
    media._active_producers.clear()
    media._last_chunk_at = time.monotonic()
    assert streams_active() is True


def test_streams_active_expires_after_window() -> None:
    media._active_producers.clear()
    media._last_chunk_at = time.monotonic() - media._STREAM_ACTIVE_WINDOW - 1
    assert streams_active() is False


@pytest.mark.asyncio
async def test_client_aware_stream_stamps_delivery() -> None:
    media._active_producers.clear()
    media._last_chunk_at = 0.0

    async def src() -> AsyncIterator[bytes]:
        yield b"x"
        await asyncio.sleep(100)

    stream = _client_aware_stream(src())
    assert await stream.__anext__() == b"x"
    assert media._last_chunk_at > 0.0  # delivery stamped the activity clock

    await reset_streams()
    with pytest.raises(asyncio.CancelledError):
        async for _chunk in stream:
            pass


@pytest.mark.asyncio
async def test_cancel_producers_runs_cleanup() -> None:
    cleaned = False
    started = asyncio.Event()

    async def runner() -> None:
        nonlocal cleaned
        try:
            started.set()
            await asyncio.sleep(100)
        finally:
            cleaned = True

    task = asyncio.create_task(runner())
    await started.wait()
    await _cancel_producers([task])
    assert task.done()
    assert cleaned is True  # the producer's finally ran (download released)


@pytest.mark.asyncio
async def test_reset_streams_spares_later_streams() -> None:
    media._active_producers.clear()

    async def forever() -> None:
        await asyncio.sleep(100)

    active = asyncio.create_task(forever())
    media._active_producers.add(active)
    active.add_done_callback(media._active_producers.discard)

    await reset_streams()
    assert active.cancelled()

    # reset_streams must not wipe the registry — a stream opened afterwards
    # (e.g. VLC's own) stays tracked and untouched by that call.
    later = asyncio.create_task(forever())
    media._active_producers.add(later)
    later.add_done_callback(media._active_producers.discard)
    await asyncio.sleep(0)
    assert not later.cancelled()
    assert later in media._active_producers

    later.cancel()
    with pytest.raises(asyncio.CancelledError):
        await later


class _FakeMediaReader:
    def __init__(
        self,
        data: bytes | None = b"0123456789abcdef",
        *,
        file_name: str | None = "video.mp4",
        mime_type: str = "video/mp4",
        probe: tuple[int, float] | None = (1_000_000, 0.5),
    ) -> None:
        self._data = data
        self._file_name = file_name
        self._mime_type = mime_type
        self._probe = probe
        self.chunk_calls = 0

    async def stream_media(self, chat_id: int, message_id: int) -> object | None:
        from corbula.telegram.readers import MediaStream

        if self._data is None:
            return None
        payload = self._data

        def _chunks(offset: int = 0) -> AsyncIterator[bytes]:
            self.chunk_calls += 1

            async def _run() -> AsyncIterator[bytes]:
                yield payload[offset:]

            return _run()

        return MediaStream(
            mime_type=self._mime_type,
            file_name=self._file_name,
            size=len(payload),
            chunks=_chunks,  # type: ignore[arg-type]
        )

    async def download_speed_probe(
        self, chat_id: int, message_id: int, limit_bytes: int
    ) -> tuple[int, float] | None:
        return self._probe


def _media_client(reader: _FakeMediaReader) -> object:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from corbula.api.dependencies import get_reader

    app = FastAPI()
    app.include_router(media.router, prefix="/api/v1")
    app.dependency_overrides[get_reader] = lambda: reader
    return TestClient(app)


def test_http_stream_media_full_range_and_404() -> None:
    from fastapi.testclient import TestClient

    client: TestClient = _media_client(_FakeMediaReader(b"abcdefghij"))  # type: ignore[assignment]
    with client:
        full = client.get("/api/v1/media/1/2")
        assert full.status_code == 200
        assert full.content == b"abcdefghij"
        assert full.headers["accept-ranges"] == "bytes"
        assert 'filename="video.mp4"' in full.headers["content-disposition"]

        ranged = client.get("/api/v1/media/1/2", headers={"Range": "bytes=2-5"})
        assert ranged.status_code == 206
        assert ranged.content == b"cdef"
        assert ranged.headers["content-range"] == "bytes 2-5/10"
        assert ranged.headers["content-length"] == "4"

        oob = client.get("/api/v1/media/1/2", headers={"Range": "bytes=100-200"})
        assert oob.status_code == 416
        assert oob.headers["content-range"] == "bytes */10"

    missing: TestClient = _media_client(_FakeMediaReader(None))  # type: ignore[assignment]
    with missing:
        assert missing.get("/api/v1/media/1/2").status_code == 404


def test_http_head_media_metadata_without_download() -> None:
    from fastapi.testclient import TestClient

    reader = _FakeMediaReader(b"abcdefghij")
    client: TestClient = _media_client(reader)  # type: ignore[assignment]
    with client:
        head = client.head("/api/v1/media/1/2")
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers["content-length"] == "10"
        assert head.headers["accept-ranges"] == "bytes"
        assert 'filename="video.mp4"' in head.headers["content-disposition"]

        head_ranged = client.head("/api/v1/media/1/2", headers={"Range": "bytes=2-5"})
        assert head_ranged.status_code == 206
        assert head_ranged.content == b""
        assert head_ranged.headers["content-range"] == "bytes 2-5/10"
        assert head_ranged.headers["content-length"] == "4"

        head_oob = client.head("/api/v1/media/1/2", headers={"Range": "bytes=50-60"})
        assert head_oob.status_code == 416
        assert head_oob.headers["content-range"] == "bytes */10"
        assert reader.chunk_calls == 0

    missing: TestClient = _media_client(_FakeMediaReader(None))  # type: ignore[assignment]
    with missing:
        assert missing.head("/api/v1/media/1/2").status_code == 404


def test_http_media_query_and_path_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from corbula import config as cfg

    monkeypatch.setenv("CORBULA_DEBUG", "true")
    cfg.get_settings.cache_clear()
    monkeypatch.setattr(media, "ffmpeg_available", lambda: True)
    client: TestClient = _media_client(_FakeMediaReader())  # type: ignore[assignment]
    try:
        with client:
            assert client.get("/api/v1/media/1/2/speedtest?mb=0").status_code == 422
            assert client.get("/api/v1/media/1/2/speedtest?mb=257").status_code == 422
            assert client.get("/api/v1/media/1/2/transcode?audio=-1").status_code == 422
            assert client.get("/api/v1/media/1/2/transcode?seek=-1").status_code == 422
            assert client.get("/api/v1/media/1/2/transcode?seek=nan").status_code == 422
            assert client.get("/api/v1/media/1/2/transcode?seek=inf").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/-1").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/0?seek=nan").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/0?dur=0").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/0?dur=inf").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/0?window=0").status_code == 422
            assert client.get("/api/v1/media/1/2/subtitle/0?window=1801").status_code == 422
    finally:
        monkeypatch.setenv("CORBULA_DEBUG", "false")
        cfg.get_settings.cache_clear()


def test_http_stream_media_unicode_filename_rfc5987() -> None:
    from fastapi.testclient import TestClient

    client: TestClient = _media_client(  # type: ignore[assignment]
        _FakeMediaReader(b"0123456789", file_name="🎬_Фильм—2026.mkv", mime_type="video/x-matroska")
    )
    with client:
        full = client.get("/api/v1/media/1/2")
        assert full.status_code == 200
        assert full.content == b"0123456789"
        cd = full.headers["content-disposition"]
        cd.encode("latin-1")  # must stay strictly ASCII/Latin-1 safe
        assert cd.startswith('inline; filename="')
        assert "filename*=UTF-8''%F0%9F%8E%AC_%D0%A4%D0%B8%D0%BB%D1%8C%D0%BC%E2%80%942026.mkv" in cd

        ranged = client.get("/api/v1/media/1/2", headers={"Range": "bytes=0-3"})
        assert ranged.status_code == 206
        assert ranged.content == b"0123"

    # Control-only and quote/CRLF inputs stay ASCII-safe with non-empty filename*.
    ctrl_only = media._content_disposition("\r\n\x00")
    assert ctrl_only == "inline; filename=\"file\"; filename*=UTF-8''file"
    injected = media._content_disposition('a"b\\c\r\nX: 1')
    assert "\r" not in injected and "\n" not in injected
    assert 'filename="a_b_cX: 1"' in injected


def test_http_speedtest_respects_debug_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from corbula import config as cfg

    monkeypatch.setenv("CORBULA_DEBUG", "false")
    cfg.get_settings.cache_clear()
    client: TestClient = _media_client(_FakeMediaReader())  # type: ignore[assignment]
    with client:
        assert client.get("/api/v1/media/1/2/speedtest").status_code == 404

    monkeypatch.setenv("CORBULA_DEBUG", "true")
    cfg.get_settings.cache_clear()
    with client:
        r = client.get("/api/v1/media/1/2/speedtest?mb=4")
        assert r.status_code == 200
        assert r.json()["megabits_per_sec"] == 16.0

    no_media: TestClient = _media_client(_FakeMediaReader(None))  # type: ignore[assignment]
    with no_media:
        assert no_media.get("/api/v1/media/1/2/speedtest").status_code == 404

    no_probe: TestClient = _media_client(_FakeMediaReader(probe=None))  # type: ignore[assignment]
    with no_probe:
        assert no_probe.get("/api/v1/media/1/2/speedtest").status_code == 404

    monkeypatch.setenv("CORBULA_DEBUG", "false")
    cfg.get_settings.cache_clear()


def test_http_tracks_transcode_subtitle_and_vlc(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from corbula.services.transcode_service import TrackInfo

    client: TestClient = _media_client(_FakeMediaReader())  # type: ignore[assignment]
    missing: TestClient = _media_client(_FakeMediaReader(None))  # type: ignore[assignment]

    monkeypatch.setattr(media, "ffmpeg_available", lambda: False)
    with client:
        assert client.get("/api/v1/media/1/2/tracks").json() == {
            "audio": [],
            "subtitle": [],
            "duration": None,
        }
        assert client.get("/api/v1/media/1/2/transcode").status_code == 503
        assert client.get("/api/v1/media/1/2/subtitle/3").status_code == 503

    async def _fake_probe(_chunks: object, **_kwargs: object) -> tuple[list[TrackInfo], float]:
        return (
            [
                TrackInfo(0, "video", "h264", None, None, True),
                TrackInfo(1, "audio", "aac", "eng", "English", True),
                TrackInfo(2, "subtitle", "subrip", "eng", "SRT", False),
                TrackInfo(3, "subtitle", "hdmv_pgs_subtitle", "eng", "PGS", False),
            ],
            120.0,
        )

    async def _fake_transcode(*_args: object, **_kwargs: object) -> AsyncIterator[bytes]:
        yield b"ftypmp42"

    async def _fake_subtitle(*_args: object, **_kwargs: object) -> AsyncIterator[bytes]:
        yield b"WEBVTT\n\n"

    monkeypatch.setattr(media, "ffmpeg_available", lambda: True)
    monkeypatch.setattr(media, "probe_tracks", _fake_probe)
    monkeypatch.setattr(media, "transcode", _fake_transcode)
    monkeypatch.setattr(media, "extract_subtitle", _fake_subtitle)

    with client:
        tracks = client.get("/api/v1/media/1/2/tracks")
        assert tracks.status_code == 200
        body = tracks.json()
        assert len(body["audio"]) == 1
        assert [s["codec"] for s in body["subtitle"]] == ["subrip"]
        assert body["duration"] == 120.0

        tc = client.get("/api/v1/media/1/2/transcode?hevc_ok=true&audio=1&seek=5")
        assert tc.status_code == 200
        assert tc.content == b"ftypmp42"
        assert tc.headers["content-type"] == "video/mp4"

        sub = client.get("/api/v1/media/1/2/subtitle/2?seek=5&dur=120&window=60")
        assert sub.status_code == 200
        assert sub.content == b"WEBVTT\n\n"
        assert "text/vtt" in sub.headers["content-type"]

        assert client.get("/api/v1/media/streams/active").status_code == 200
        assert client.post("/api/v1/media/streams/reset").status_code == 204

    with missing:
        assert missing.get("/api/v1/media/1/2/tracks").status_code == 404
        assert missing.get("/api/v1/media/1/2/transcode").status_code == 404
        assert missing.get("/api/v1/media/1/2/subtitle/2").status_code == 404


def test_http_external_players_and_vlc(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    client: TestClient = _media_client(_FakeMediaReader())  # type: ignore[assignment]
    missing: TestClient = _media_client(_FakeMediaReader(None))  # type: ignore[assignment]

    launched: list[tuple[str, str]] = []
    avail_map = {"vlc": True, "frame": False, "mpv": True, "iina": False}
    monkeypatch.setattr(media, "available_players", lambda: avail_map)
    with client:
        avail = client.get("/api/v1/media/external-players")
        assert avail.status_code == 200
        assert avail.json() == avail_map

    monkeypatch.setattr(media, "player_available", lambda _p: False)
    with client:
        assert client.post("/api/v1/media/1/2/vlc").status_code == 503
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
            == 503
        )
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "mpv"}).status_code
            == 503
        )
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "iina"}).status_code
            == 503
        )
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "mplayer"}).status_code
            == 422
        )

    monkeypatch.setattr(media, "player_available", lambda _p: True)
    monkeypatch.setattr(media, "launch_player", lambda p, url: launched.append((p, url)))
    with client:
        assert client.post("/api/v1/media/1/2/vlc").status_code == 204
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
            == 204
        )
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "mpv"}).status_code
            == 204
        )
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "iina"}).status_code
            == 204
        )
    assert launched == [
        ("vlc", "http://testserver/api/v1/media/1/2"),
        ("frame", "http://testserver/api/v1/media/1/2"),
        ("mpv", "http://testserver/api/v1/media/1/2"),
        ("iina", "http://testserver/api/v1/media/1/2"),
    ]

    with missing:
        assert missing.post("/api/v1/media/1/2/vlc").status_code == 404
        assert (
            missing.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
            == 404
        )

    def _raise_val(_p: str, _url: str) -> None:
        raise ValueError("non-loopback")

    def _raise_missing(_p: str, _url: str) -> None:
        raise FileNotFoundError("gone")

    def _raise_os(_p: str, _url: str) -> None:
        raise OSError("spawn failed")

    monkeypatch.setattr(media, "launch_player", _raise_val)
    with client:
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
            == 400
        )

    monkeypatch.setattr(media, "launch_player", _raise_missing)
    with client:
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "frame"}).status_code
            == 503
        )

    monkeypatch.setattr(media, "launch_player", _raise_os)
    with client:
        assert (
            client.post("/api/v1/media/1/2/external-player", json={"player": "vlc"}).status_code
            == 503
        )
