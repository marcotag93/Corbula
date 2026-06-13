"""Single-flight download dedup and size eviction for ThumbnailCache."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from corbula.services.thumbnail_cache import ThumbnailCache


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
