"""Codec selection + ffprobe parsing for the mkv/avi transcode pipeline."""

from __future__ import annotations

import asyncio
import sys
import time
from asyncio.subprocess import PIPE
from collections.abc import AsyncGenerator

import pytest

import corbula.services.transcode_service as ts
from corbula.services.transcode_service import (
    _COPYABLE_VIDEO,
    _COPYABLE_VIDEO_HEVC,
    _codec_args,
    _parse_codecs,
    _parse_duration,
    _parse_tracks,
    _seek_offset,
    _select_audio,
    extract_subtitle,
)


def test_copy_when_h264_aac() -> None:
    args = _codec_args("h264", "aac")
    assert args == ["-c:v", "copy", "-c:a", "copy"]


@pytest.mark.asyncio
async def test_close_proc_closes_pipes() -> None:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys; sys.stdin.read()",
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
    )
    await ts._terminate(proc)
    assert proc.returncode is not None
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        for fd in (0, 1, 2):
            pipe = transport.get_pipe_transport(fd)
            assert pipe is None or pipe.is_closing()


def test_copy_video_transcode_audio() -> None:
    args = _codec_args("h264", "ac3")
    assert args[:2] == ["-c:v", "copy"]
    assert "-c:a" in args and "aac" in args


def test_transcode_video_copy_mp3_audio() -> None:
    args = _codec_args("mpeg4", "mp3")
    assert "libx264" in args
    assert args[-2:] == ["-c:a", "copy"]


def test_unknown_audio_is_reencoded_not_dropped() -> None:
    args = _codec_args("hevc", None)
    assert "libx264" in args
    assert "-an" not in args
    assert args[-4:] == ["-c:a", "aac", "-b:a", "128k"]


def test_hevc_copy_when_enabled() -> None:
    args = _codec_args("hevc", "aac", hevc_copy=True)
    # Copied HEVC is tagged hvc1 so the built-in (Chromium) player accepts it.
    assert args == ["-c:v", "copy", "-tag:v", "hvc1", "-c:a", "copy"]


def test_copied_h264_has_no_hevc_tag() -> None:
    args = _codec_args("h264", "aac", hevc_copy=True)
    assert "-tag:v" not in args


def test_reencoded_hevc_has_no_hevc_tag() -> None:
    # When HEVC is re-encoded to H.264 the hvc1 tag must not be applied.
    args = _codec_args("hevc", "aac", hevc_copy=False)
    assert "-tag:v" not in args


def test_hevc_reencoded_when_disabled() -> None:
    args = _codec_args("hevc", "aac", hevc_copy=False)
    assert "libx264" in args
    assert args[-2:] == ["-c:a", "copy"]


def test_h264_always_copied_regardless_of_hevc_flag() -> None:
    for flag in (True, False):
        args = _codec_args("h264", "aac", hevc_copy=flag)
        assert args[:2] == ["-c:v", "copy"]


def test_copyable_video_sets() -> None:
    assert "h264" in _COPYABLE_VIDEO
    assert "hevc" not in _COPYABLE_VIDEO
    assert "h264" in _COPYABLE_VIDEO_HEVC
    assert "hevc" in _COPYABLE_VIDEO_HEVC


def test_reencode_forces_short_gop() -> None:
    args = _codec_args("vp9", "opus")
    assert "-g" in args


def test_parse_codecs_picks_first_of_each() -> None:
    raw = (
        b'{"streams":[{"codec_type":"video","codec_name":"h264"},'
        b'{"codec_type":"audio","codec_name":"aac"}]}'
    )
    assert _parse_codecs(raw) == ("h264", "aac")


def test_parse_codecs_handles_garbage() -> None:
    assert _parse_codecs(b"not json") == (None, None)
    assert _parse_codecs(b"") == (None, None)


_TRACKS_JSON = (
    b'{"streams":['
    b'{"index":0,"codec_type":"video","codec_name":"h264"},'
    b'{"index":1,"codec_type":"audio","codec_name":"aac",'
    b'"tags":{"language":"eng","title":"English"},"disposition":{"default":1}},'
    b'{"index":2,"codec_type":"audio","codec_name":"ac3","tags":{"language":"ita"}},'
    b'{"index":3,"codec_type":"subtitle","codec_name":"subrip","tags":{"language":"eng"}}'
    b"]}"
)


def test_parse_tracks_reads_metadata() -> None:
    tracks = _parse_tracks(_TRACKS_JSON)
    assert [t.kind for t in tracks] == ["video", "audio", "audio", "subtitle"]
    eng = tracks[1]
    assert eng.index == 1 and eng.language == "eng" and eng.title == "English"
    assert eng.default is True
    assert tracks[2].default is False


def test_parse_tracks_handles_garbage() -> None:
    assert _parse_tracks(b"not json") == []
    assert _parse_tracks(b"") == []


def test_select_audio_picks_requested_index() -> None:
    tracks = _parse_tracks(_TRACKS_JSON)
    assert _select_audio(tracks, 2) == ("0:2", "ac3")


def test_select_audio_falls_back_to_first_when_missing() -> None:
    tracks = _parse_tracks(_TRACKS_JSON)
    assert _select_audio(tracks, 99) == ("0:a:0", "aac")
    assert _select_audio(tracks, None) == ("0:a:0", "aac")


def test_select_audio_no_audio_streams() -> None:
    assert _select_audio([], None) == ("0:a:0", None)


def test_parse_duration_reads_format() -> None:
    assert _parse_duration(b'{"format":{"duration":"3600.5"}}') == 3600.5


def test_parse_duration_handles_missing_or_garbage() -> None:
    assert _parse_duration(b'{"format":{}}') is None
    assert _parse_duration(b'{"format":{"duration":"nan"}}') is None
    assert _parse_duration(b'{"format":{"duration":"inf"}}') is None
    assert _parse_duration(b'{"format":{"duration":"-5"}}') is None
    assert _parse_duration(b"not json") is None
    assert _parse_duration(b"") is None


def test_seek_offset_proportional_to_position() -> None:
    # Halfway through a 100 s / 1000-byte file -> ~byte 500.
    assert _seek_offset(50.0, 100.0, 1000) == 500


def test_seek_offset_disabled_cases() -> None:
    assert _seek_offset(0.0, 100.0, 1000) is None  # no seek requested
    assert _seek_offset(50.0, None, 1000) is None  # unknown duration
    assert _seek_offset(50.0, 100.0, None) is None  # unknown size
    assert _seek_offset(float("nan"), 100.0, 1000) is None
    assert _seek_offset(float("inf"), 100.0, 1000) is None
    assert _seek_offset(50.0, float("nan"), 1000) is None
    assert _seek_offset(50.0, float("inf"), 1000) is None


def test_seek_offset_clamped_within_file() -> None:
    assert _seek_offset(200.0, 100.0, 1000) == 999


def _subtitle_args(monkeypatch, **kwargs) -> list[str]:
    """Drive ``extract_subtitle`` with ffmpeg stubbed out, capturing its argv."""
    captured: dict[str, list[str]] = {}

    async def fake_filter(make_chunks, seek_to=None):  # type: ignore[no-untyped-def]
        if False:
            yield b""

    async def fake_pump(src, args):  # type: ignore[no-untyped-def]
        captured["args"] = args
        await src.aclose()
        if False:
            yield b""

    monkeypatch.setattr(ts, "filter_mkv", fake_filter)
    monkeypatch.setattr(ts, "_pump", fake_pump)

    async def chunks(_offset: int) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    async def run() -> None:
        async for _ in extract_subtitle(chunks, 3, **kwargs):
            pass

    asyncio.run(run())
    return captured["args"]


def test_extract_subtitle_window_caps_output(monkeypatch) -> None:
    args = _subtitle_args(monkeypatch, window=120.0)
    assert "-t" in args
    assert args[args.index("-t") + 1] == "120.000"
    assert args[-3:] == ["-f", "webvtt", "pipe:1"]


def test_extract_subtitle_without_window_reads_to_eof(monkeypatch) -> None:
    assert "-t" not in _subtitle_args(monkeypatch)


def test_probe_cache_roundtrip() -> None:
    ts._probe_cache.clear()
    result = ts.ProbeResult(tuple(_parse_tracks(_TRACKS_JSON)), 3600.5)
    ts._probe_cache_put(("c", "m"), result)
    assert ts._probe_cache_get(("c", "m")) is result
    assert ts._probe_cache_get(("c", "other")) is None
    assert ts._probe_cache_get(None) is None


def test_probe_cache_expires() -> None:
    ts._probe_cache.clear()
    result = ts.ProbeResult((), None)
    ts._probe_cache[("c", "m")] = (time.monotonic() - ts._PROBE_TTL - 1, result)
    assert ts._probe_cache_get(("c", "m")) is None
    assert ("c", "m") not in ts._probe_cache


def test_probe_cache_bounded() -> None:
    ts._probe_cache.clear()
    for i in range(ts._PROBE_CACHE_MAX + 50):
        ts._probe_cache_put(("c", i), ts.ProbeResult((), None))
    assert len(ts._probe_cache) <= ts._PROBE_CACHE_MAX


def test_probe_tracks_caches_and_reuses(monkeypatch) -> None:
    ts._probe_cache.clear()
    calls = {"probe": 0}

    async def fake_filter(make_chunks, seek_to=None):  # type: ignore[no-untyped-def]
        yield b"head"

    async def fake_ffprobe(blob):  # type: ignore[no-untyped-def]
        calls["probe"] += 1
        return _TRACKS_JSON

    monkeypatch.setattr(ts, "filter_mkv", fake_filter)
    monkeypatch.setattr(ts, "_ffprobe_raw", fake_ffprobe)

    async def chunks(_offset: int) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    async def run() -> tuple[int, int]:
        await ts.probe_tracks(chunks, cache_key=("c", "m"))
        first = calls["probe"]
        await ts.probe_tracks(chunks, cache_key=("c", "m"))
        return first, calls["probe"]

    first, second = asyncio.run(run())
    assert first == 1
    assert second == 1  # second call served from cache, no extra ffprobe


@pytest.mark.asyncio
async def test_drain_stderr_is_bounded_ring() -> None:
    from collections import deque

    reader = asyncio.StreamReader()
    reader.feed_data(b"A" * 5000 + b"B" * 5000 + b"TAIL-MARKER")
    reader.feed_eof()

    sink: deque[bytes] = deque()
    await ts._drain_stderr(reader, sink, max_bytes=1024)
    collected = b"".join(sink)
    assert len(collected) == 1024
    assert collected.endswith(b"TAIL-MARKER")


@pytest.mark.asyncio
async def test_ffprobe_raw_times_out_and_terminates(monkeypatch: pytest.MonkeyPatch) -> None:
    real_exec = asyncio.create_subprocess_exec

    async def _hanging_probe(*_args: object, **kwargs: object) -> asyncio.subprocess.Process:
        return await real_exec(
            sys.executable,
            "-c",
            "import time; time.sleep(30)",
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    monkeypatch.setattr(ts, "_FFPROBE_TIMEOUT", 0.1)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _hanging_probe)

    raw = await ts._ffprobe_raw(b"corrupt-header")
    assert raw == b""


@pytest.mark.asyncio
async def test_transcode_seek_uses_probe_cache_without_head_prefetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ts._probe_cache.clear()
    key = ("chat", 42)
    ts._probe_cache_put(key, ts.ProbeResult(tuple(_parse_tracks(_TRACKS_JSON)), 100.0))

    filter_seeks: list[int | None] = []
    probe_calls = 0

    async def fake_filter(
        _make_chunks: object, seek_to: int | None = None
    ) -> AsyncGenerator[bytes, None]:
        filter_seeks.append(seek_to)
        yield b"seeked-data"

    async def fake_ffprobe(_blob: bytes) -> bytes:
        nonlocal probe_calls
        probe_calls += 1
        return _TRACKS_JSON

    async def fake_pump(
        src: AsyncGenerator[bytes, None], _args: list[str]
    ) -> AsyncGenerator[bytes, None]:
        async for chunk in src:
            yield chunk

    monkeypatch.setattr(ts, "filter_mkv", fake_filter)
    monkeypatch.setattr(ts, "_ffprobe_raw", fake_ffprobe)
    monkeypatch.setattr(ts, "_pump", fake_pump)

    async def chunks(_offset: int) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    out = [
        c
        async for c in ts.transcode(
            chunks,
            audio_index=2,
            seek_seconds=50.0,
            size=1000,
            cache_key=key,
        )
    ]
    assert out == [b"seeked-data"]
    assert probe_calls == 0
    # Must open filter_mkv once directly at the seek offset (no offset-0 prefetch).
    assert filter_seeks == [500]


@pytest.mark.asyncio
async def test_probe_tracks_does_not_cache_empty_failed_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ts._probe_cache.clear()
    responses = [b"", _TRACKS_JSON]
    calls = 0

    async def fake_filter(
        _make_chunks: object, seek_to: int | None = None
    ) -> AsyncGenerator[bytes, None]:
        yield b"head"

    async def fake_ffprobe(_blob: bytes) -> bytes:
        nonlocal calls
        calls += 1
        return responses.pop(0)

    monkeypatch.setattr(ts, "filter_mkv", fake_filter)
    monkeypatch.setattr(ts, "_ffprobe_raw", fake_ffprobe)

    async def chunks(_offset: int) -> AsyncGenerator[bytes, None]:
        if False:
            yield b""

    tracks1, dur1 = await ts.probe_tracks(chunks, cache_key=("c", 99))
    assert tracks1 == [] and dur1 is None
    assert ts._probe_cache_get(("c", 99)) is None

    tracks2, _ = await ts.probe_tracks(chunks, cache_key=("c", 99))
    assert len(tracks2) == 4
    assert calls == 2
    assert ts._probe_cache_get(("c", 99)) is not None


@pytest.mark.asyncio
async def test_ffprobe_and_pump_suppress_windows_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    is_real_win = sys.platform.startswith("win")
    # POSIX leaves creationflags/startupinfo unset.
    monkeypatch.setattr(ts.sys, "platform", "linux")
    assert ts._subprocess_kwargs() == {}

    # Windows sets CREATE_NO_WINDOW + hidden STARTUPINFO on both ffprobe and ffmpeg.
    monkeypatch.setattr(ts.sys, "platform", "win32")
    expected_flag = 0x08000000
    expected_use_show = 0x00000001
    expected_sw_hide = 0
    monkeypatch.setattr(ts.subprocess, "CREATE_NO_WINDOW", expected_flag, raising=False)
    monkeypatch.setattr(ts.subprocess, "STARTF_USESHOWWINDOW", expected_use_show, raising=False)
    monkeypatch.setattr(ts.subprocess, "SW_HIDE", expected_sw_hide, raising=False)
    if not is_real_win:

        class _FakeStartupInfo:
            def __init__(self) -> None:
                self.dwFlags = 0
                self.wShowWindow = 1

        monkeypatch.setattr(ts.subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)
    kw = ts._subprocess_kwargs()
    assert kw["creationflags"] == expected_flag
    assert (kw["creationflags"] & 0x00000008) == 0  # never DETACHED_PROCESS
    assert (kw["startupinfo"].dwFlags & expected_use_show) == expected_use_show
    assert kw["startupinfo"].wShowWindow == expected_sw_hide

    real_exec = asyncio.create_subprocess_exec
    seen_kwargs: list[dict[str, object]] = []

    async def _capturing_exec(*_args: object, **kwargs: object) -> asyncio.subprocess.Process:
        seen_kwargs.append(dict(kwargs))
        extra = (
            {k: kwargs[k] for k in ("creationflags", "startupinfo") if k in kwargs}
            if is_real_win
            else {}
        )
        # Spawn a real silent Python child that echoes stdin -> stdout then exits.
        return await real_exec(
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())",
            stdin=kwargs["stdin"],
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
            **extra,
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _capturing_exec)

    raw = await ts._ffprobe_raw(b"{}")
    assert raw == b"{}"

    async def _src() -> AsyncGenerator[bytes, None]:
        yield b"chunk"

    pumped = [chunk async for chunk in ts._pump(_src(), ["ffmpeg"])]
    assert pumped == [b"chunk"]
    assert len(seen_kwargs) == 2
    assert all(call.get("creationflags") == expected_flag for call in seen_kwargs)
    assert all("startupinfo" in call for call in seen_kwargs)
