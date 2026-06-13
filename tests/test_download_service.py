"""DownloadService.open_file: launches the OS viewer only for ready files."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from corbula.config import Settings
from corbula.services import download_service as ds
from corbula.services.download_service import (
    DownloadJob,
    DownloadService,
    DownloadStatus,
)


def _service(tmp_path: Path) -> DownloadService:
    return DownloadService(settings=Settings(data_dir=tmp_path))


class _FakeReader:
    def __init__(self, written: Path | None) -> None:
        self._written = written

    async def download_file(
        self,
        chat_id: int,
        message_id: int,
        dest: Path,
        progress_cb: object | None = None,
    ) -> Path | None:
        if self._written is not None:
            self._written.write_bytes(b"data")
        return self._written


def test_open_file_unknown_job_returns_none(tmp_path: Path) -> None:
    assert _service(tmp_path).open_file("missing") is None


def test_open_file_missing_file_returns_none(tmp_path: Path) -> None:
    service = _service(tmp_path)
    job = DownloadJob(id="j1", chat_id=1, message_id=2, dest_path=tmp_path / "gone.png")
    service._jobs[job.id] = job
    assert service.open_file("j1") is None


def test_open_file_launches_default_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(tmp_path)
    target = tmp_path / "photo.png"
    target.write_bytes(b"x")
    job = DownloadJob(
        id="j2",
        chat_id=1,
        message_id=2,
        dest_path=target,
        status=DownloadStatus.DONE,
    )
    service._jobs[job.id] = job

    opened: list[Path] = []
    monkeypatch.setattr(ds, "_open_with_default_app", opened.append)

    assert service.open_file("j2") == target
    assert opened == [target]


@pytest.mark.asyncio
async def test_run_adopts_reader_returned_path(tmp_path: Path) -> None:
    actual = tmp_path / "real.jpg"
    service = DownloadService(
        reader=_FakeReader(actual),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
    )
    job = DownloadJob(id="j", chat_id=1, message_id=2, dest_path=tmp_path / "guess.bin")

    await service._run(job)

    assert job.status is DownloadStatus.DONE
    assert job.dest_path == actual
    assert service.open_file("j") is None  # job not registered via start()
    service._jobs[job.id] = job
    assert service.open_file("j") == actual


def test_cancel_unknown_job_returns_false(tmp_path: Path) -> None:
    assert _service(tmp_path).cancel("missing") is False


@pytest.mark.asyncio
async def test_cancel_marks_cancelled_and_removes_partial(tmp_path: Path) -> None:
    started = asyncio.Event()

    class _SlowReader:
        async def download_file(
            self,
            chat_id: int,
            message_id: int,
            dest: Path,
            progress_cb: object | None = None,
        ) -> Path:
            Path(dest).write_bytes(b"partial")
            started.set()
            await asyncio.sleep(60)
            return dest

    service = DownloadService(
        reader=_SlowReader(),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
    )
    job = DownloadJob(id="j", chat_id=1, message_id=2, dest_path=tmp_path / "clip.bin")
    service._jobs[job.id] = job
    task = asyncio.create_task(service._run(job))
    service._tasks[job.id] = task
    await started.wait()

    assert service.cancel(job.id) is True
    with pytest.raises(asyncio.CancelledError):
        await task

    assert job.status is DownloadStatus.CANCELLED
    assert not job.dest_path.exists()


@pytest.mark.asyncio
async def test_run_marks_error_when_no_media(tmp_path: Path) -> None:
    service = DownloadService(
        reader=_FakeReader(None),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
    )
    job = DownloadJob(id="j", chat_id=1, message_id=2, dest_path=tmp_path / "x.bin")

    await service._run(job)

    assert job.status is DownloadStatus.ERROR
    assert job.error == "No downloadable media"


class _FakeSettingsService:
    def __init__(self, downloads_dir: Path) -> None:
        self._dir = downloads_dir

    async def resolve_downloads_dir(self) -> Path:
        return self._dir


def _local_service(tmp_path: Path) -> DownloadService:
    return DownloadService(
        settings=Settings(data_dir=tmp_path),
        settings_service=_FakeSettingsService(tmp_path),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_list_files_newest_first_files_only(tmp_path: Path) -> None:
    service = _local_service(tmp_path)
    old = tmp_path / "old.bin"
    old.write_bytes(b"aa")
    new = tmp_path / "new.bin"
    new.write_bytes(b"b")
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    (tmp_path / "subdir").mkdir()
    (tmp_path / ".hidden").write_bytes(b"x")

    files = await service.list_files()

    assert [f.name for f in files] == ["new.bin", "old.bin"]
    assert files[0].size == 1
    assert files[1].size == 2
    assert all(f.mtime_iso for f in files)


@pytest.mark.asyncio
async def test_open_local_rejects_traversal_and_missing(tmp_path: Path) -> None:
    service = _local_service(tmp_path)
    (tmp_path / "ok.txt").write_bytes(b"x")

    assert await service.open_local("../etc/passwd") is None
    assert await service.open_local("missing.txt") is None
    assert await service.open_local("") is None


@pytest.mark.asyncio
async def test_open_and_reveal_local_launch_for_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _local_service(tmp_path)
    target = tmp_path / "photo.png"
    target.write_bytes(b"x")
    opened: list[Path] = []
    revealed: list[Path] = []
    monkeypatch.setattr(ds, "_open_with_default_app", opened.append)
    monkeypatch.setattr(ds, "_open_in_file_manager", revealed.append)

    assert await service.open_local("photo.png") == target
    assert await service.reveal_local("photo.png") == target
    assert opened == [target]
    assert revealed == [target]
