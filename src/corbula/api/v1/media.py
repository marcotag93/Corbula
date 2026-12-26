"""Media streaming proxy — pipes Telegram bytes to the webview, no disk file.

Honours HTTP Range requests so the webview can seek within audio/video without
downloading the whole file; the requested range is fetched directly from
Telegram via ``iter_download(offset=…)``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import AsyncGenerator
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse

from ...config import get_settings
from ...services.external_player_service import (
    PLAYER_LABELS,
    ExternalPlayerName,
    available_players,
    launch_player,
    player_available,
)
from ...services.transcode_service import (
    TEXT_SUBTITLE_CODECS,
    TrackInfo,
    extract_subtitle,
    ffmpeg_available,
    probe_tracks,
    transcode,
)
from ...telegram.readers import TelegramReader
from ..dependencies import get_reader
from ..schemas import ExternalPlayerIn, ExternalPlayersOut, MediaTrackOut, MediaTracksOut

router = APIRouter(prefix="/media", tags=["media"])
_logger = logging.getLogger(__name__)

_ALIGN = 4096  # Telegram requires GetFile offsets to be 4 KiB-aligned.
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")
_ASCII_PRINTABLE_MIN = 0x20
_ASCII_PRINTABLE_MAX = 0x7E


# In-flight stream producers, so they can be cancelled on app shutdown instead
# of leaking as "Task was destroyed but it is pending" when the app exits mid-play.
_active_producers: set[asyncio.Task[None]] = set()

# Monotonic time of the last media chunk delivered to any client. Read by
# /streams/active (the auto-lock deferral signal) to cover VLC, which grabs a big
# chunk fast then closes the connection.
_last_chunk_at: float = 0.0
_STREAM_ACTIVE_WINDOW = 120.0  # seconds since the last delivered chunk


def streams_active() -> bool:
    """True while a media stream is open *or* delivered data recently.

    Two signals, because VLC has two patterns and neither alone is enough: an
    open producer (a connection is live, e.g. a back-pressured in-app stream) OR a
    chunk delivered within ``_STREAM_ACTIVE_WINDOW`` (VLC pulled a burst then
    closed the connection but is still playing/refilling). The union keeps the
    session unlocked exactly while a player is still pulling bytes — the only
    window where an auto-lock (which would 423 the next ``/media`` request) hurts.
    Once a player has the whole file and goes silent, both clear and the lock can
    fire — harmless, since nothing more is fetched."""
    if _active_producers:
        return True
    return _last_chunk_at > 0.0 and (time.monotonic() - _last_chunk_at) < _STREAM_ACTIVE_WINDOW


async def _cancel_producers(tasks: list[asyncio.Task[None]]) -> None:
    """Cancel the given producers and wait for their cleanup to finish.

    Cancelling a producer runs its ``finally`` → ``source.aclose()``, which
    cascades to the ffmpeg pump + Telegram download cleanup."""
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(BaseException):
            await task


async def shutdown_streams() -> None:
    """Cancel every in-flight media producer (called from the app lifespan)."""
    await _cancel_producers(list(_active_producers))
    _active_producers.clear()


async def reset_streams() -> None:
    """Release the producers alive *right now* — the viewer closing or VLC taking
    over. Snapshots the current set so a stream opened afterwards (e.g. VLC's own)
    is never caught; finished ones drop out via their ``add_done_callback``."""
    await _cancel_producers(list(_active_producers))


async def _client_aware_stream(
    source: AsyncGenerator[bytes, None],
    expected: int | None = None,
) -> AsyncGenerator[bytes, None]:
    """Stream ``source`` to the client with deterministic source cleanup.

    Production runs in a separate task so its ``finally`` → ``source.aclose()``
    (the ffmpeg pump + Telegram download teardown) is guaranteed even when the
    response is interrupted — Starlette/asyncio do not promptly ``aclose`` an
    abandoned response-body generator, so a bare generator would leak the
    download until GC and starve the download slots.

    Crucially we do **not** poll ``request.is_disconnected()`` here: that reads
    from the same ASGI ``receive`` channel as Starlette's own disconnect
    listener and would steal the ``http.disconnect`` event, leaving Starlette to
    send a final body frame that under-runs the declared ``Content-Length``
    (uvicorn then raises "Response content shorter than Content-Length"). Letting
    Starlette see the disconnect lets it cancel this body cleanly instead. On a
    server-side cancel (``reset_streams`` / shutdown) or a source error we
    re-raise so the response aborts rather than finalising a short body.

    ``expected`` (the declared ``Content-Length``) is a final guard: if the
    source ends cleanly but short — e.g. a Telegram ``iter_download`` that stops
    early without raising — we abort instead of letting the response under-run
    its length header.
    """
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=8)
    error: BaseException | None = None
    delivered = 0

    async def produce() -> None:
        nonlocal error
        try:
            async for chunk in source:
                await queue.put(chunk)
        except asyncio.CancelledError:
            raise  # reset/shutdown: mark the task cancelled so we abort below
        except Exception as exc:  # a failed source must abort, not truncate
            error = exc
        finally:
            with contextlib.suppress(Exception):
                await source.aclose()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    producer = asyncio.create_task(produce())
    _active_producers.add(producer)
    producer.add_done_callback(_active_producers.discard)
    try:
        while True:
            # Once production has stopped and the buffer is drained, we are done —
            # this also covers the sentinel being dropped because the queue was
            # full when the producer was cancelled.
            if producer.done() and queue.empty():
                break
            item = await queue.get()
            if item is None:
                break
            delivered += len(item)
            globals()["_last_chunk_at"] = time.monotonic()
            yield item
        if error is not None:
            raise error
        if producer.cancelled():
            # Cut short by reset/shutdown on a still-open response: raise so no
            # short terminal frame is sent under the declared Content-Length.
            raise asyncio.CancelledError
        if expected is not None and delivered < expected:
            raise RuntimeError(f"media source ended early: {delivered} of {expected} bytes")
    finally:
        producer.cancel()
        with contextlib.suppress(BaseException):
            await producer
        with contextlib.suppress(Exception):
            await source.aclose()


# Literal "/streams/*" routes are declared before "/{chat_id}/{message_id}" so
# they never collide with the integer path parameters.
@router.get("/streams/active")
async def streams_active_state() -> dict[str, bool]:
    """Report whether a media stream is currently delivering.

    The client's auto-lock timer polls this (only once GUI-idle) so an active
    in-app or VLC playback defers the lock instead of dying mid-movie."""
    return {"active": streams_active()}


@router.post("/streams/reset", status_code=204)
async def reset_active_streams() -> None:
    """Tear down every in-flight media stream — called when the viewer closes (so
    re-opening starts fresh) and before launching VLC (so it doesn't contend with
    leftover built-in player downloads)."""
    await reset_streams()


@router.get("/external-players", response_model=ExternalPlayersOut)
async def get_external_players() -> ExternalPlayersOut:
    """Report which allowlisted external video players are installed on the host."""
    return ExternalPlayersOut(**(await asyncio.to_thread(available_players)))


class _RangeNotSatisfiableError(Exception):
    """Raised when a syntactically valid Range header lies outside the media."""


def _media_headers(chat_id: int, message_id: int, file_name: str | None) -> dict[str, str]:
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=31536000, immutable",
        "ETag": f'"{chat_id}-{message_id}"',
    }
    if file_name:
        headers["Content-Disposition"] = _content_disposition(file_name)
    return headers


@router.head("/{chat_id}/{message_id}")
async def head_media(
    chat_id: int,
    message_id: int,
    range_header: str | None = Header(default=None, alias="Range"),
    reader: TelegramReader = Depends(get_reader),
) -> Response:
    """Return media metadata headers without starting a Telegram download."""
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")

    headers = _media_headers(chat_id, message_id, media.file_name)
    try:
        span = _parse_range(range_header, media.size)
    except _RangeNotSatisfiableError:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{media.size}", "Accept-Ranges": "bytes"},
        )
    if span is None:
        if media.size is not None:
            headers["Content-Length"] = str(media.size)
        return Response(status_code=200, media_type=media.mime_type, headers=headers)

    start, end = span
    headers["Content-Range"] = f"bytes {start}-{end}/{media.size}"
    headers["Content-Length"] = str(end - start + 1)
    return Response(status_code=206, media_type=media.mime_type, headers=headers)


@router.get("/{chat_id}/{message_id}")
async def stream_media(
    chat_id: int,
    message_id: int,
    range_header: str | None = Header(default=None, alias="Range"),
    reader: TelegramReader = Depends(get_reader),
) -> Response:
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")

    # Bytes are immutable per (chat, msg), so the webview may cache them hard.
    headers = _media_headers(chat_id, message_id, media.file_name)

    try:
        span = _parse_range(range_header, media.size)
    except _RangeNotSatisfiableError:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{media.size}", "Accept-Ranges": "bytes"},
        )
    if span is None:
        # No Content-Length on the full-file path: Telegram's reported size is
        # unreliable for some media (notably photos, where it can exceed the
        # bytes iter_download actually delivers), which would under-run the
        # header and fail the response.
        # Trade-off: an early-ending download on this path can't be detected (no
        # declared length to under-run), so no `expected=` guard is passed.
        return StreamingResponse(
            _client_aware_stream(media.chunks(0)),
            media_type=media.mime_type,
            headers=headers,
        )

    start, end = span
    aligned = start - (start % _ALIGN)
    length = end - start + 1
    headers["Content-Range"] = f"bytes {start}-{end}/{media.size}"
    headers["Content-Length"] = str(length)
    body = _ranged(media.chunks(aligned), skip=start - aligned, length=length)
    return StreamingResponse(
        _client_aware_stream(body, expected=length),
        status_code=206,
        media_type=media.mime_type,
        headers=headers,
    )


@router.get("/{chat_id}/{message_id}/speedtest")
async def speedtest(
    chat_id: int,
    message_id: int,
    mb: int = Query(default=32, ge=1, le=256),
    reader: TelegramReader = Depends(get_reader),
) -> dict[str, object]:
    """Measure raw Telegram download throughput (no player back-pressure).

    Pulls up to ``mb`` MiB (time-capped) straight from Telethon and reports the
    rate — useful for telling a slow link apart from player-paced streaming.
    Diagnostic only: available when ``CORBULA_DEBUG`` is set.
    """
    if not get_settings().debug:
        raise HTTPException(status_code=404, detail="Not found")
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")

    probe = await reader.download_speed_probe(chat_id, message_id, mb * 1024 * 1024)
    if probe is None:
        raise HTTPException(status_code=404, detail="No media")
    received, raw_seconds = probe
    seconds = max(raw_seconds, 1e-6)
    mbit = round(received * 8 / 1_000_000 / seconds, 1)
    _logger.info("speedtest: %d bytes in %.2fs = %.1f Mbit/s", received, seconds, mbit)
    return {
        "file_size_mb": round((media.size or 0) / 1_000_000, 1),
        "MB_per_sec": round(received / 1_000_000 / seconds, 1),
        "megabits_per_sec": mbit,
        "seconds": round(seconds, 2),
    }


@router.get("/{chat_id}/{message_id}/tracks", response_model=MediaTracksOut)
async def media_tracks(
    chat_id: int,
    message_id: int,
    reader: TelegramReader = Depends(get_reader),
) -> MediaTracksOut:
    """List the audio + subtitle tracks so the player can offer a switcher."""
    if not ffmpeg_available():
        return MediaTracksOut()
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")
    tracks, duration = await probe_tracks(media.chunks, cache_key=(chat_id, message_id))

    def _out(track: TrackInfo) -> MediaTrackOut:
        return MediaTrackOut(
            index=track.index,
            kind=track.kind,
            codec=track.codec,
            language=track.language,
            title=track.title,
            default=track.default,
        )

    return MediaTracksOut(
        audio=[_out(t) for t in tracks if t.kind == "audio"],
        # Only text subtitles can become WebVTT <track>s; skip bitmap ones.
        subtitle=[
            _out(t) for t in tracks if t.kind == "subtitle" and t.codec in TEXT_SUBTITLE_CODECS
        ],
        duration=duration,
    )


@router.get("/{chat_id}/{message_id}/transcode")
async def transcode_media(
    chat_id: int,
    message_id: int,
    hevc_ok: bool = False,
    audio: int | None = Query(default=None, ge=0),
    seek: float = Query(default=0.0, ge=0.0, allow_inf_nan=False),
    reader: TelegramReader = Depends(get_reader),
) -> StreamingResponse:
    """Remux/transcode mkv/avi to fragmented MP4 the webview can play (no disk).

    ``audio`` selects which audio track (absolute stream index) to mux; absent,
    the first audio stream is used. ``seek`` (seconds) resumes mid-file so an
    audio-track switch needn't restart playback from the beginning.
    """
    if not ffmpeg_available():
        raise HTTPException(status_code=503, detail="ffmpeg is required to play this file")
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")
    body = transcode(
        media.chunks,
        hevc_copy=hevc_ok,
        audio_index=audio,
        seek_seconds=seek,
        size=media.size,
        cache_key=(chat_id, message_id),
    )
    return StreamingResponse(
        _client_aware_stream(body),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{chat_id}/{message_id}/subtitle/{index}")
async def subtitle_track(
    chat_id: int,
    message_id: int,
    index: int = Path(..., ge=0),
    seek: float = Query(default=0.0, ge=0.0, allow_inf_nan=False),
    dur: float | None = Query(default=None, gt=0.0, allow_inf_nan=False),
    window: float | None = Query(default=None, gt=0.0, le=1800.0, allow_inf_nan=False),
    reader: TelegramReader = Depends(get_reader),
) -> StreamingResponse:
    """Stream one embedded subtitle track (by stream index) as WebVTT.

    ``seek`` (seconds) resumes extraction near the current position so cues show
    up promptly instead of after ffmpeg reads the whole file from the start.
    ``window`` (seconds) caps the extracted span so the response finishes quickly
    — the browser only renders a ``<track>`` once it has fully loaded, so an
    open-ended stream never displays. ``dur`` (container duration, from a prior
    ``/tracks`` call) avoids a re-probe.
    """
    if not ffmpeg_available():
        raise HTTPException(status_code=503, detail="ffmpeg is required for subtitles")
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")
    body = extract_subtitle(
        media.chunks,
        index,
        seek_seconds=seek,
        size=media.size,
        duration=dur,
        window=window,
        cache_key=(chat_id, message_id),
    )
    return StreamingResponse(
        _client_aware_stream(body),
        media_type="text/vtt",
        headers={"Cache-Control": "no-store"},
    )


async def _open_in_external_player(
    chat_id: int,
    message_id: int,
    player: ExternalPlayerName,
    request: Request,
    reader: TelegramReader,
) -> None:
    label = PLAYER_LABELS[player]
    if not await asyncio.to_thread(player_available, player):
        raise HTTPException(status_code=503, detail=f"{label} is not installed")
    media = await reader.stream_media(chat_id, message_id)
    if media is None:
        raise HTTPException(status_code=404, detail="No media")
    base = str(request.base_url).rstrip("/")
    url = f"{base}/api/v1/media/{chat_id}/{message_id}"
    try:
        await asyncio.to_thread(launch_player, player, url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail=f"{label} is not installed") from exc
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"Failed to launch {label}") from exc


@router.post("/{chat_id}/{message_id}/external-player", status_code=204)
async def open_in_external_player(
    chat_id: int,
    message_id: int,
    payload: ExternalPlayerIn,
    request: Request,
    reader: TelegramReader = Depends(get_reader),
) -> None:
    """Launch an allowlisted external player (VLC, Frame Player, mpv, or IINA) on raw ``/media``."""
    await _open_in_external_player(chat_id, message_id, payload.player, request, reader)


@router.post("/{chat_id}/{message_id}/vlc", status_code=204)
async def open_in_vlc(
    chat_id: int,
    message_id: int,
    request: Request,
    reader: TelegramReader = Depends(get_reader),
) -> None:
    """Backward-compatible wrapper that launches VLC on raw ``/media``."""
    await _open_in_external_player(chat_id, message_id, "vlc", request, reader)


def _content_disposition(name: str) -> str:
    """RFC 5987 ASCII-safe Content-Disposition header for Unicode filenames."""
    cleaned = name.replace("\r", "").replace("\n", "").replace("\x00", "")
    ascii_fallback = "".join(
        (
            ch
            if _ASCII_PRINTABLE_MIN <= ord(ch) <= _ASCII_PRINTABLE_MAX and ch not in {'"', "\\"}
            else "_"
        )
        for ch in cleaned
    ).strip()
    if not ascii_fallback:
        ascii_fallback = "file"
    encoded = quote(cleaned or ascii_fallback, safe="")
    return f"inline; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


def _parse_range(header: str | None, size: int | None) -> tuple[int, int] | None:
    if not header or size is None:
        return None
    match = _RANGE_RE.fullmatch(header.strip())
    if not match:
        return None
    start_s, end_s = match.group(1), match.group(2)
    if start_s == "" and end_s == "":
        return None
    if start_s == "":
        suffix = int(end_s)
        if suffix == 0 or size <= 0:
            raise _RangeNotSatisfiableError
        start, end = max(0, size - suffix), size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
        if end_s and start > end:
            return None
        if size <= 0 or start >= size:
            raise _RangeNotSatisfiableError
    return start, min(end, size - 1)


async def _ranged(
    chunks: AsyncGenerator[bytes, None], *, skip: int, length: int
) -> AsyncGenerator[bytes, None]:
    remaining = length
    to_skip = skip
    try:
        async for chunk in chunks:
            if remaining <= 0:
                break
            data = chunk
            if to_skip:
                if len(data) <= to_skip:
                    to_skip -= len(data)
                    continue
                data = data[to_skip:]
                to_skip = 0
            if len(data) > remaining:
                data = data[:remaining]
            remaining -= len(data)
            yield data
    finally:
        await chunks.aclose()
