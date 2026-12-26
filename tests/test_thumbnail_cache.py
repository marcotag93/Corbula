"""Single-flight download dedup and size eviction for ThumbnailCache."""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from corbula.services.thumbnail_cache import ThumbnailCache, detect_image_media_type


@pytest.mark.asyncio
async def test_returns_existing_without_downloading(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    dest = cache.path_for(1, 2)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"jpg")

    calls = 0

    async def download(path: Path) -> Path | None:
        nonlocal calls
        calls += 1
        return path

    assert await cache.get_or_download(1, 2, download) == dest
    assert calls == 0


@pytest.mark.asyncio
async def test_single_flight_dedups_concurrent_downloads(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(path: Path) -> Path | None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpg")
        return path

    waiters = [asyncio.create_task(cache.get_or_download(7, 9, download)) for _ in range(5)]
    await started.wait()
    release.set()
    results = await asyncio.gather(*waiters)

    assert calls == 1  # five concurrent requests, one download
    assert all(r == cache.path_for(7, 9) for r in results)


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_abort_shared_download(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    release = asyncio.Event()
    finished = False

    async def download(path: Path) -> Path | None:
        nonlocal finished
        await release.wait()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpg")
        finished = True
        return path

    leader = asyncio.create_task(cache.get_or_download(1, 1, download))
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cache.get_or_download(1, 1, download))
    await asyncio.sleep(0)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    release.set()
    assert await waiter == cache.path_for(1, 1)
    assert finished is True


@pytest.mark.asyncio
async def test_concurrency_cap_bounds_simultaneous_downloads(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0, max_concurrent=2)
    active = 0
    peak = 0
    release = asyncio.Event()

    async def download(path: Path) -> Path | None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await release.wait()
        active -= 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpg")
        return path

    waiters = [asyncio.create_task(cache.get_or_download(1, i, download)) for i in range(5)]
    await asyncio.sleep(0)  # let the cap-bounded ones start
    release.set()
    await asyncio.gather(*waiters)

    assert peak <= 2  # five distinct thumbs, at most two downloading at once


@pytest.mark.asyncio
async def test_startup_sweep_evicts_oldest_over_cap(tmp_path: Path) -> None:
    # Three 100-byte files, cap 250 → evict down to <=225 (0.9 * 250), oldest first.
    cache = ThumbnailCache(tmp_path, max_bytes=250)
    sub = tmp_path / "1"
    sub.mkdir()
    paths = []
    for i, mtime in enumerate((1000, 2000, 3000)):
        p = sub / f"{i}.jpg"
        p.write_bytes(b"x" * 100)
        os.utime(p, (mtime, mtime))
        paths.append(p)

    await cache.startup_sweep()

    assert not paths[0].exists()  # oldest evicted
    assert paths[1].exists()
    assert paths[2].exists()


@pytest.mark.asyncio
async def test_startup_sweep_noop_when_unlimited(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    p = tmp_path / "keep.jpg"
    p.write_bytes(b"x" * 10_000)
    await cache.startup_sweep()
    assert p.exists()


@pytest.mark.asyncio
async def test_download_triggers_sweep_over_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("corbula.services.thumbnail_cache._SWEEP_EVERY", 1)
    cache = ThumbnailCache(tmp_path, max_bytes=150)
    sub = tmp_path / "1"
    sub.mkdir()
    old = sub / "0.jpg"
    old.write_bytes(b"x" * 100)
    os.utime(old, (1000, 1000))

    async def download(path: Path) -> Path | None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 100)
        return path

    await cache.get_or_download(1, 5, download)

    assert not old.exists()  # the new write pushed over cap → oldest evicted
    assert cache.path_for(1, 5).exists()


@pytest.mark.asyncio
async def test_atomic_write_hides_partial_file_and_cleans_up_on_error(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    dest = cache.path_for(2, 10)
    seen_targets: list[Path] = []
    partial_written = asyncio.Event()
    release = asyncio.Event()

    async def download_ok(path: Path) -> Path | None:
        seen_targets.append(path)
        assert path != dest
        assert ".tmp." in path.name
        path.write_bytes(b"half")
        partial_written.set()
        await release.wait()
        path.write_bytes(b"full-jpeg")
        return path

    first = asyncio.create_task(cache.get_or_download(2, 10, download_ok))
    await partial_written.wait()
    # Final destination must not exist while the temp write is in progress.
    assert not dest.exists()
    second = asyncio.create_task(cache.get_or_download(2, 10, download_ok))
    await asyncio.sleep(0)
    release.set()

    r1, r2 = await asyncio.gather(first, second)
    assert r1 == dest and r2 == dest
    assert dest.read_bytes() == b"full-jpeg"
    assert len(seen_targets) == 1
    assert not list(dest.parent.glob("*.tmp.*"))

    # A failing download must leave neither dest nor temp files behind.
    dest_fail = cache.path_for(2, 11)

    async def download_fail(path: Path) -> Path | None:
        path.write_bytes(b"corrupt")
        raise OSError("network dropped")

    with pytest.raises(OSError, match="network dropped"):
        await cache.get_or_download(2, 11, download_fail)

    assert not dest_fail.exists()
    assert not list(dest_fail.parent.glob("*.tmp.*"))


@pytest.mark.asyncio
async def test_inflight_checked_before_dest_exists(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=0)
    dest = cache.path_for(3, 12)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Simulate a pre-existing file while an in-flight download is registered.
    dest.write_bytes(b"stale")
    future: asyncio.Future[Path | None] = asyncio.get_running_loop().create_future()
    cache._inflight[(3, 12)] = future

    waiter = asyncio.create_task(cache.get_or_download(3, 12, lambda p: asyncio.sleep(0, p)))
    await asyncio.sleep(0)
    assert not waiter.done()

    future.set_result(dest)
    assert await waiter == dest


@pytest.mark.asyncio
async def test_lru_hit_refreshes_mtime_and_preserves_hot_thumb_during_sweep(
    tmp_path: Path,
) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=250)
    sub = tmp_path / "1"
    sub.mkdir()
    paths = []
    for i, mtime in enumerate((1000, 2000, 3000)):
        p = sub / f"{i}.jpg"
        p.write_bytes(b"x" * 100)
        os.utime(p, (mtime, mtime))
        paths.append(p)

    async def unused(_path: Path) -> Path | None:
        raise AssertionError("should not download on cache hit")

    # Hitting the oldest file promotes it to most-recently-used.
    assert await cache.get_or_download(1, 0, unused) == paths[0]
    assert paths[0].stat().st_mtime > 3000

    await cache.startup_sweep()
    assert paths[0].exists()
    assert not paths[1].exists()
    assert paths[2].exists()


@pytest.mark.asyncio
async def test_lru_touch_is_throttled_and_ignores_utime_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = ThumbnailCache(tmp_path, max_bytes=1024, touch_min_age=3600.0)
    dest = cache.path_for(4, 1)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"jpg")
    recent = time.time() - 60.0
    os.utime(dest, (recent, recent))
    before = dest.stat().st_mtime

    utime_calls = 0
    real_utime = os.utime

    def spy_utime(path: os.PathLike[str] | str, times: tuple[float, float] | None = None) -> None:
        nonlocal utime_calls
        utime_calls += 1
        real_utime(path, times)

    monkeypatch.setattr(os, "utime", spy_utime)

    async def unused(_path: Path) -> Path | None:
        raise AssertionError("should not download")

    assert await cache.get_or_download(4, 1, unused) == dest
    assert utime_calls == 0
    assert dest.stat().st_mtime == pytest.approx(before, abs=1.0)

    # Stale mtime triggers touch, and PermissionError on utime must not fail the hit.
    real_utime(dest, (1000.0, 1000.0))

    def boom_utime(_path: os.PathLike[str] | str, _times: object = None) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(os, "utime", boom_utime)
    assert await cache.get_or_download(4, 1, unused) == dest

    # Unbounded cache (max_bytes=0) must skip os.utime even for stale files.
    unbounded = ThumbnailCache(tmp_path, max_bytes=0, touch_min_age=3600.0)
    unbounded_utime_calls = 0

    def fail_if_called(_path: os.PathLike[str] | str, _times: object = None) -> None:
        nonlocal unbounded_utime_calls
        unbounded_utime_calls += 1

    monkeypatch.setattr(os, "utime", fail_if_called)
    assert await unbounded.get_or_download(4, 1, unused) == dest
    assert unbounded_utime_calls == 0


def test_detect_image_media_type(tmp_path: Path) -> None:
    cases = [
        ("a.jpg", b"\xff\xd8\xff\xe0rest", "image/jpeg"),
        ("b.jpg", b"\x89PNG\r\n\x1a\nrest", "image/png"),
        ("c.jpg", b"RIFF\x12\x34\x56\x78WEBPVP8 ", "image/webp"),
        ("d.jpg", b"GIF89a\x01\x00", "image/gif"),
        ("e.jpg", b"GIF87a\x01\x00", "image/gif"),
        ("f.jpg", b"unknown-bytes", "image/jpeg"),
        ("g.jpg", b"", "image/jpeg"),
    ]
    for name, data, expected in cases:
        p = tmp_path / name
        p.write_bytes(data)
        assert detect_image_media_type(p) == expected
    assert detect_image_media_type(tmp_path / "missing.jpg") == "image/jpeg"
