"""On-the-fly remux/transcode of Telegram video into fragmented MP4.

Telegram bytes are piped through ffmpeg and yielded as browser-playable MP4
fragments — nothing touches the disk. Containers Chromium cannot decode
(mkv, avi) become a fragmented MP4: the video/audio tracks are stream-copied
when already H.264/AAC, otherwise re-encoded to H.264/AAC.

The Telegram stream is first passed through :func:`mkv_filter.filter_mkv`,
which drops bulky non-essential mkv header elements (e.g. a large Attachments
block placed before the media) so playback starts without downloading them. The
leading bytes of the filtered stream are buffered and handed to ffprobe for
codec detection, then the same buffer plus the rest are fed to ffmpeg. The
underlying download is opened once and closed cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import shutil
import subprocess
import sys
import time
from asyncio.subprocess import PIPE
from collections import deque
from collections.abc import AsyncGenerator, Callable, Hashable, Iterable
from dataclasses import dataclass
from typing import Any

from .mkv_filter import filter_mkv

logger = logging.getLogger(__name__)

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
_OUT_CHUNK = 1 << 18  # 256 KiB
_PROBE_LIMIT = 1 << 21  # 2 MiB buffered for codec detection (probe is best-effort)
_FFPROBE_TIMEOUT = 15.0  # seconds
_STDERR_MAX_BYTES = 16 * 1024  # cap buffered subprocess stderr (ring tail)
_GOP = "48"  # keyframe interval on re-encode, so fragments flush quickly
_COPYABLE_AUDIO = ("aac", "mp3")
_SENTINEL = object()

# Textt subtitle codecs ffmpeg can convert to WebVTT for the built-in <track>.
# Bitmap subtitles (PGS/VobSub/DVB) can't become text.
TEXT_SUBTITLE_CODECS = frozenset(
    {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text", "subviewer", "microdvd"}
)

ChunkFactory = Callable[[int], AsyncGenerator[bytes, None]]


def ffmpeg_available() -> bool:
    return shutil.which(FFMPEG) is not None and shutil.which(FFPROBE) is not None


def _subprocess_kwargs() -> dict[str, Any]:
    """Suppress Windows console/Terminal windows for ffmpeg and ffprobe."""
    if not sys.platform.startswith("win"):
        return {}
    kwargs: dict[str, Any] = {}
    no_window = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if no_window:
        kwargs["creationflags"] = no_window
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    startf_use = int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0))
    if startupinfo_cls is not None and startf_use:
        info = startupinfo_cls()
        info.dwFlags |= startf_use
        info.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = info
    return kwargs


_COPYABLE_VIDEO = {"h264"}
_COPYABLE_VIDEO_HEVC = {"h264", "hevc"}


def _codec_args(
    video_codec: str | None,
    audio_codec: str | None,
    *,
    hevc_copy: bool = False,
) -> list[str]:
    copyable = _COPYABLE_VIDEO_HEVC if hevc_copy else _COPYABLE_VIDEO
    if video_codec in copyable:
        args = ["-c:v", "copy"]
        if video_codec == "hevc":
            # Stream-copied HEVC must carry the 'hvc1' tag: Chromium's MP4/MSE
            # demuxer (the built-in player) rejects ffmpeg's default 'hev1', so
            # without this the copied H.265 stream won't play in the GUI. VLC
            # accepts either tag, so this is safe for both consumers.
            args += ["-tag:v", "hvc1"]
    else:
        args = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-g",
            _GOP,
        ]
    if audio_codec in _COPYABLE_AUDIO:
        args += ["-c:a", "copy"]
    else:
        args += ["-c:a", "aac", "-b:a", "128k"]
    return args


@dataclass(frozen=True, slots=True)
class TrackInfo:
    index: int  # absolute ffprobe stream index (used for ffmpeg -map 0:<index>)
    kind: str  # "video" | "audio" | "subtitle"
    codec: str | None
    language: str | None
    title: str | None
    default: bool


@dataclass(frozen=True, slots=True)
class ProbeResult:
    tracks: tuple[TrackInfo, ...]
    duration: float | None


# Telegram media is immutable per (chat, msg), so a head probe (tracks +
# container duration) never goes stale within a run. Cache it so re-opening a
# video, switching audio, and the subtitle window skip the redundant ffprobe
# spawn (and, on the seek/resume paths, the Telegram head-pull). The TTL is only
# memory hygiene, not invalidation. ``cache_key`` is opaque (callers pass
# ``(chat_id, message_id)``); ``None`` disables caching.
_PROBE_TTL = 300.0
_PROBE_CACHE_MAX = 256
_probe_cache: dict[Hashable, tuple[float, ProbeResult]] = {}


def _probe_cache_get(key: Hashable | None) -> ProbeResult | None:
    if key is None:
        return None
    entry = _probe_cache.get(key)
    if entry is None:
        return None
    ts, result = entry
    if time.monotonic() - ts >= _PROBE_TTL:
        del _probe_cache[key]
        return None
    return result


def _probe_cache_put(key: Hashable | None, result: ProbeResult) -> None:
    if key is None:
        return
    now = time.monotonic()
    cache = _probe_cache
    if len(cache) >= _PROBE_CACHE_MAX:
        for stale in [k for k, (ts, _) in cache.items() if now - ts >= _PROBE_TTL]:
            del cache[stale]
        while len(cache) >= _PROBE_CACHE_MAX:
            del cache[next(iter(cache))]  # evict oldest (insertion order)
    cache[key] = (now, result)


async def _ffprobe_raw(blob: bytes) -> bytes:
    """Run ffprobe over the leading bytes of a file and return its JSON output."""
    proc = await asyncio.create_subprocess_exec(
        FFPROBE,
        "-loglevel",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        "-i",
        "pipe:0",
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        **_subprocess_kwargs(),
    )
    assert proc.stdin is not None and proc.stdout is not None

    async def _feed() -> None:
        try:
            proc.stdin.write(blob)  # type: ignore[union-attr]
            await proc.stdin.drain()  # type: ignore[union-attr]
        except OSError:
            pass
        finally:
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]

    errbuf: deque[bytes] = deque()
    feeder = asyncio.create_task(_feed())
    err_task = asyncio.create_task(_drain_stderr(proc.stderr, errbuf))
    raw = b""
    timed_out = False
    try:

        async def _collect() -> bytes:
            out = await proc.stdout.read()  # type: ignore[union-attr]
            await proc.wait()
            return out

        raw = await asyncio.wait_for(_collect(), timeout=_FFPROBE_TIMEOUT)
    except TimeoutError:
        timed_out = True
        logger.warning("ffprobe timed out after %.1fs", _FFPROBE_TIMEOUT)
        await _terminate(proc)
    finally:
        if proc.returncode is None:
            await _terminate(proc)
        feeder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await feeder
        with contextlib.suppress(asyncio.CancelledError):
            await err_task
        # Release the ffprobe pipe transports now, not on GC.
        _close_proc(proc)
    if not raw and not timed_out:
        err = b"".join(errbuf).decode("utf-8", "replace").strip()
        logger.warning(
            "ffprobe produced no output (exit=%s): %s", proc.returncode, err or "(no stderr)"
        )
    return raw


def _parse_tracks(raw: bytes) -> list[TrackInfo]:
    """Parse ffprobe JSON into a list of audio/video/subtitle tracks."""
    try:
        streams = json.loads(raw or b"{}").get("streams", [])
    except (ValueError, TypeError):
        return []
    tracks: list[TrackInfo] = []
    for stream in streams:
        kind = stream.get("codec_type")
        index = stream.get("index")
        if kind not in ("video", "audio", "subtitle") or not isinstance(index, int):
            continue
        tags = stream.get("tags") or {}
        disposition = stream.get("disposition") or {}
        tracks.append(
            TrackInfo(
                index=index,
                kind=kind,
                codec=stream.get("codec_name"),
                language=tags.get("language"),
                title=tags.get("title"),
                default=bool(disposition.get("default")),
            )
        )
    return tracks


def _parse_duration(raw: bytes) -> float | None:
    """Read the container duration (seconds) from ffprobe's format block."""
    try:
        fmt = json.loads(raw or b"{}").get("format") or {}
    except (ValueError, TypeError):
        return None
    try:
        val = float(fmt["duration"])
    except (KeyError, ValueError, TypeError):
        return None
    return val if math.isfinite(val) and val > 0 else None


def _seek_offset(seek_seconds: float, duration: float | None, size: int | None) -> int | None:
    """Estimate the byte offset for ``seek_seconds`` from duration + size."""
    if (
        not math.isfinite(seek_seconds)
        or seek_seconds <= 0
        or duration is None
        or not math.isfinite(duration)
        or duration <= 0
        or not size
        or size <= 0
    ):
        return None
    return max(0, min(size - 1, int(size * seek_seconds / duration)))


def _select_audio(tracks: list[TrackInfo], audio_index: int | None) -> tuple[str, str | None]:
    """Resolve the ffmpeg audio -map target + that track's codec. Falls back to
    the first audio stream when the requested index is absent."""
    audios = [t for t in tracks if t.kind == "audio"]
    if audio_index is not None:
        for track in audios:
            if track.index == audio_index:
                return f"0:{audio_index}", track.codec
    return "0:a:0", audios[0].codec if audios else None


def _parse_codecs(raw: bytes) -> tuple[str | None, str | None]:
    try:
        streams = json.loads(raw or b"{}").get("streams", [])
    except (ValueError, TypeError):
        return None, None
    video = audio = None
    for stream in streams:
        kind = stream.get("codec_type")
        if kind == "video" and video is None:
            video = stream.get("codec_name")
        elif kind == "audio" and audio is None:
            audio = stream.get("codec_name")
    return video, audio


async def _chain(
    prefix: list[bytes], rest: AsyncGenerator[bytes, None]
) -> AsyncGenerator[bytes, None]:
    """Yield the buffered prefix, then the remainder of the live stream."""
    try:
        for chunk in prefix:
            yield chunk
        async for chunk in rest:
            yield chunk
    finally:
        await rest.aclose()


async def _feed_queue(
    stdin: asyncio.StreamWriter,
    queue: asyncio.Queue[bytes | object],
) -> None:
    """Drain queue into ffmpeg stdin."""
    try:
        while True:
            item = await queue.get()
            if item is _SENTINEL:
                break
            stdin.write(item)  # type: ignore[arg-type]
            await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        with contextlib.suppress(Exception):
            stdin.close()


async def _drain_stderr(
    stderr: asyncio.StreamReader | None,
    sink: deque[bytes],
    max_bytes: int = _STDERR_MAX_BYTES,
) -> None:
    """Collect the trailing ``max_bytes`` of subprocess stderr so failures log without OOM."""
    if stderr is None:
        return
    total = 0
    with contextlib.suppress(Exception):
        while True:
            line = await stderr.read(4096)
            if not line:
                break
            if len(line) >= max_bytes:
                sink.clear()
                sink.append(line[-max_bytes:])
                total = max_bytes
                continue
            sink.append(line)
            total += len(line)
            while total > max_bytes and sink:
                overflow = total - max_bytes
                head = sink[0]
                if len(head) <= overflow:
                    sink.popleft()
                    total -= len(head)
                else:
                    sink[0] = head[overflow:]
                    total -= overflow


async def _enqueue_stream(
    stream: AsyncGenerator[bytes, None],
    queue: asyncio.Queue[bytes | object],
) -> None:
    """Read from async stream and push chunks into the queue."""
    try:
        async for chunk in stream:
            await queue.put(chunk)
    finally:
        # Close the source first (releases the Telegram download); only then post
        # the sentinel, non-blocking — a blocking put on a full, no-longer-drained
        # queue would hang here when the consumer aborts.
        with contextlib.suppress(Exception):
            await stream.aclose()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(_SENTINEL)


async def probe_tracks(
    make_chunks: ChunkFactory,
    *,
    cache_key: Hashable | None = None,
) -> tuple[list[TrackInfo], float | None]:
    """List the tracks + container duration of a file (from its leading bytes).

    A cache hit (see ``cache_key``) skips the head-pull and ffprobe entirely.
    """
    cached = _probe_cache_get(cache_key)
    if cached is not None:
        return list(cached.tracks), cached.duration
    src = filter_mkv(make_chunks)
    prefix: list[bytes] = []
    buffered = 0
    try:
        async for chunk in src:
            prefix.append(chunk)
            buffered += len(chunk)
            if buffered >= _PROBE_LIMIT:
                break
    finally:
        await src.aclose()
    raw = await _ffprobe_raw(b"".join(prefix))
    tracks, duration = _parse_tracks(raw), _parse_duration(raw)
    if tracks or duration is not None:
        _probe_cache_put(cache_key, ProbeResult(tuple(tracks), duration))
    return tracks, duration


async def _pump(src: AsyncGenerator[bytes, None], args: list[str]) -> AsyncGenerator[bytes, None]:
    """Feed ``src`` into an ffmpeg process (stdin) and yield its stdout."""
    queue: asyncio.Queue[bytes | object] = asyncio.Queue(maxsize=32)
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=PIPE,
        stdout=PIPE,
        stderr=PIPE,
        **_subprocess_kwargs(),
    )
    assert proc.stdin is not None and proc.stdout is not None

    errbuf: deque[bytes] = deque()
    err_task = asyncio.create_task(_drain_stderr(proc.stderr, errbuf))
    enqueue_task = asyncio.create_task(_enqueue_stream(src, queue))
    feeder = asyncio.create_task(_feed_queue(proc.stdin, queue))
    produced = 0
    try:
        while True:
            data = await proc.stdout.read(_OUT_CHUNK)
            if not data:
                break
            produced += len(data)
            yield data
    finally:
        # Kill ffmpeg FIRST: on an aborted read it may be blocked writing to the
        # now-unread stdout pipe, so it never exits on its own — draining stderr
        # before killing would hang here and orphan the pipe transports.
        await _terminate(proc)
        enqueue_task.cancel()
        feeder.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await enqueue_task
        with contextlib.suppress(asyncio.CancelledError):
            await feeder
        with contextlib.suppress(asyncio.CancelledError):
            await err_task
        _log_ffmpeg_result(produced, proc.returncode, errbuf)


async def transcode(
    make_chunks: ChunkFactory,
    *,
    hevc_copy: bool = False,
    audio_index: int | None = None,
    seek_seconds: float = 0.0,
    size: int | None = None,
    cache_key: Hashable | None = None,
) -> AsyncGenerator[bytes, None]:
    cached = _probe_cache_get(cache_key)
    fast_seek = (
        _seek_offset(seek_seconds, cached.duration, size)
        if seek_seconds > 0 and cached is not None
        else None
    )
    if fast_seek is not None and cached is not None:
        # Cache hit on a mid-file seek (e.g. audio switch): skip the 2 MiB head
        # prefetch and jump straight to the seeked stream.
        tracks = list(cached.tracks)
        combined = filter_mkv(make_chunks, seek_to=fast_seek)
    else:
        src = filter_mkv(make_chunks)
        prefix: list[bytes] = []
        buffered = 0
        fetch_start = time.monotonic()
        try:
            async for chunk in src:
                prefix.append(chunk)
                buffered += len(chunk)
                if buffered >= _PROBE_LIMIT:
                    break
        except BaseException:
            await src.aclose()
            raise

        fetch_secs = max(time.monotonic() - fetch_start, 1e-6)
        logger.info(
            "transcode: prefetched %.1f MiB in %.2fs (%.1f Mbit/s, unthrottled)",
            buffered / 1048576,
            fetch_secs,
            buffered * 8 / 1e6 / fetch_secs,
        )
        if cached is not None:
            tracks = list(cached.tracks)
            duration = cached.duration
        else:
            head_raw = await _ffprobe_raw(b"".join(prefix))
            tracks = _parse_tracks(head_raw)
            duration = _parse_duration(head_raw)
            if tracks or duration is not None:
                _probe_cache_put(cache_key, ProbeResult(tuple(tracks), duration))

        # Resume near a position by re-opening the source seeked past the header,
        # rather than re-downloading from the start. Falls back to a clean start.
        seek_to = _seek_offset(seek_seconds, duration, size)
        if seek_to is not None:
            await src.aclose()
            combined = filter_mkv(make_chunks, seek_to=seek_to)
        else:
            combined = _chain(prefix, src)

    video_codec = next((t.codec for t in tracks if t.kind == "video"), None)
    audio_map, audio_codec = _select_audio(tracks, audio_index)
    codec_args = _codec_args(video_codec, audio_codec, hevc_copy=hevc_copy)

    args = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-probesize",
        "1048576",
        "-analyzeduration",
        "2000000",
        "-i",
        "pipe:0",
        "-map",
        "0:v:0?",
        "-map",
        f"{audio_map}?",
        *codec_args,
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "-flush_packets",
        "1",
        "-f",
        "mp4",
        "pipe:1",
    ]
    logger.info(
        "transcode: video=%s audio=%s (%s) -> %s",
        video_codec,
        audio_codec,
        audio_map,
        " ".join(codec_args),
    )
    pump = _pump(combined, args)
    try:
        async for data in pump:
            yield data
    finally:
        await pump.aclose()


async def _probe_duration(make_chunks: ChunkFactory) -> float | None:
    """Read just the container duration from the file's leading bytes."""
    src = filter_mkv(make_chunks)
    prefix: list[bytes] = []
    buffered = 0
    try:
        async for chunk in src:
            prefix.append(chunk)
            buffered += len(chunk)
            if buffered >= _PROBE_LIMIT:
                break
    finally:
        await src.aclose()
    return _parse_duration(await _ffprobe_raw(b"".join(prefix)))


async def extract_subtitle(
    make_chunks: ChunkFactory,
    index: int,
    *,
    seek_seconds: float = 0.0,
    size: int | None = None,
    duration: float | None = None,
    window: float | None = None,
    cache_key: Hashable | None = None,
) -> AsyncGenerator[bytes, None]:
    """Extract one subtitle track (by absolute stream index) as WebVTT.

    ``seek_seconds`` re-opens the source past the header so cues near the current
    position are produced first — otherwise ffmpeg must read the whole file from
    the start (subtitles are interleaved throughout) before the relevant cues
    appear. ``window`` (seconds) caps the output so ffmpeg stops after that span
    of cues instead of reading to EOF — the response finishes promptly, which is
    what lets the browser's ``<track>`` actually render (it only shows cues once
    the whole VTT has loaded). WebVTT cue times are absolute, so windows still
    line up with the player. ``duration`` (when known from a prior ``/tracks``
    probe) avoids re-probing.
    """
    seek_to = None
    if seek_seconds > 0 and size:
        if duration is None:
            cached = _probe_cache_get(cache_key)
            duration = cached.duration if cached is not None else await _probe_duration(make_chunks)
        seek_to = _seek_offset(seek_seconds, duration, size)
    src = filter_mkv(make_chunks, seek_to=seek_to)
    args = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-map",
        f"0:{index}",
    ]
    if window and window > 0:
        args += ["-t", f"{window:.3f}"]
    args += ["-f", "webvtt", "pipe:1"]
    pump = _pump(src, args)
    try:
        async for data in pump:
            yield data
    finally:
        await pump.aclose()


def _close_proc(proc: asyncio.subprocess.Process) -> None:
    """Close a subprocess' pipe transports now, not on GC — avoids the Windows
    Proactor "unclosed transport" / "I/O operation on closed pipe" warnings when
    a process is killed mid-stream (e.g. a subtitle/transcode reader aborts).

    Relies on the CPython-internal ``Process._transport`` (tied to the project's
    Python 3.11 pin); ``test_close_proc_closes_pipes`` fails loudly on a bump."""
    transport = getattr(proc, "_transport", None)
    if transport is None:
        return
    for fd in (0, 1, 2):
        with contextlib.suppress(Exception):
            pipe = transport.get_pipe_transport(fd)
            if pipe is not None:
                pipe.close()
    with contextlib.suppress(Exception):
        transport.close()


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(ProcessLookupError):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()
    _close_proc(proc)


def _log_ffmpeg_result(produced: int, returncode: int | None, errbuf: Iterable[bytes]) -> None:
    err = b"".join(errbuf).decode("utf-8", "replace").strip()
    log = logger.warning if (produced == 0 or returncode not in (0, None)) else logger.info
    log(
        "ffmpeg transcode produced %d bytes, exit=%s: %s",
        produced,
        returncode,
        err or "(no stderr)",
    )
