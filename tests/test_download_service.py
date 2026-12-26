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
from corbula.services.download_service import (
    _open_in_file_manager as _real_open_in_file_manager,
)
from corbula.services.download_service import (
    _open_with_default_app as _real_open_with_default_app,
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
async def test_run_adopts_reader_returned_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    actual = tmp_path / "real.jpg"
    service = DownloadService(
        reader=_FakeReader(actual),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
    )
    job = DownloadJob(id="j", chat_id=1, message_id=2, dest_path=tmp_path / "guess.bin")
    opened: list[Path] = []
    monkeypatch.setattr(ds, "_open_with_default_app", opened.append)

    await service._run(job)

    assert job.status is DownloadStatus.DONE
    assert job.dest_path == actual
    assert service.open_file("j") is None  # job not registered via start()
    service._jobs[job.id] = job
    assert service.open_file("j") == actual
    assert opened == [actual]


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
async def test_open_local_rejects_traversal_ads_and_missing(tmp_path: Path) -> None:
    service = _local_service(tmp_path)
    (tmp_path / "ok.txt").write_bytes(b"x")

    bad_names = (
        "../etc/passwd",
        r"..\evil.exe",
        "ok.txt:stream",
        ".",
        "..",
        "a\x00b",
        "missing.txt",
        "",
    )
    for bad in bad_names:
        assert await service.open_local(bad) is None


@pytest.mark.asyncio
async def test_open_local_rejects_symlink_escape(tmp_path: Path) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_bytes(b"secret")
    link = dl_dir / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable without privilege on this host")

    service = _local_service(dl_dir)
    assert await service.open_local("link.txt") is None
    assert await service.reveal_local("link.txt") is None


@pytest.mark.asyncio
async def test_local_path_rejects_symlink_and_outside_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    target = dl_dir / "file.txt"
    target.write_bytes(b"ok")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")

    service = _local_service(dl_dir)

    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path, "is_symlink", lambda self: True if self == target.resolve() else orig_is_symlink(self)
    )
    assert await service._local_path("file.txt") is None

    monkeypatch.undo()
    orig_resolve = Path.resolve

    def _escape_resolve(self: Path, strict: bool = False) -> Path:
        if strict and self.name == "file.txt":
            return orig_resolve(outside, strict=True)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", _escape_resolve)
    assert await service._local_path("file.txt") is None


@pytest.mark.asyncio
async def test_cancel_all_cancels_running_tasks_and_clears_jobs(tmp_path: Path) -> None:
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
        settings_service=_FakeSettingsService(tmp_path),  # type: ignore[arg-type]
    )
    job = await service.start(1, 2, "clip.bin")
    await started.wait()

    await service.cancel_all()
    assert service.list_jobs() == []
    assert not job.dest_path.exists()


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


def test_open_and_reveal_require_done_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    target = tmp_path / "partial.bin"
    target.write_bytes(b"half")
    for status in (
        DownloadStatus.QUEUED,
        DownloadStatus.RUNNING,
        DownloadStatus.ERROR,
        DownloadStatus.CANCELLED,
    ):
        job = DownloadJob(
            id=f"j-{status.value}",
            chat_id=1,
            message_id=2,
            dest_path=target,
            status=status,
        )
        service._jobs[job.id] = job
        assert service.open_file(job.id) is None
        assert service.reveal(job.id) is None


@pytest.mark.asyncio
async def test_downloads_serialize_to_single_stream_and_cleanup_on_error(tmp_path: Path) -> None:
    active = 0
    peak = 0
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class _SerialReader:
        async def download_file(
            self,
            chat_id: int,
            message_id: int,
            dest: Path,
            progress_cb: object | None = None,
        ) -> Path | None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                Path(dest).write_bytes(b"part")
                if message_id == 1:
                    first_started.set()
                    await release_first.wait()
                    return dest
                raise RuntimeError("boom")
            finally:
                active -= 1

    service = DownloadService(
        reader=_SerialReader(),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
        settings_service=_FakeSettingsService(tmp_path),  # type: ignore[arg-type]
    )
    j1 = await service.start(1, 1, "same.bin")
    j2 = await service.start(1, 2, "same.bin")
    assert j1.dest_path != j2.dest_path  # O_EXCL reserved distinct paths

    await first_started.wait()
    # In-flight downloads are excluded from list_files().
    assert await service.list_files() == []
    release_first.set()
    await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    assert peak == 1
    assert j1.status is DownloadStatus.DONE
    assert j1.dest_path.exists()
    assert j2.status is DownloadStatus.ERROR
    assert not j2.dest_path.exists()  # partial cleaned up on Exception

    files = await service.list_files()
    assert [f.name for f in files] == [j1.dest_path.name]
    assert files[0].mtime_iso.endswith("+00:00")


@pytest.mark.asyncio
async def test_finished_jobs_are_pruned_and_shutdown_cancels_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ds, "_MAX_FINISHED_JOBS", 3)
    service = _local_service(tmp_path)
    for i in range(5):
        service._jobs[f"done-{i}"] = DownloadJob(
            id=f"done-{i}",
            chat_id=1,
            message_id=i,
            dest_path=tmp_path / f"{i}.bin",
            status=DownloadStatus.DONE,
        )
    service._jobs["running"] = DownloadJob(
        id="running",
        chat_id=1,
        message_id=99,
        dest_path=tmp_path / "r.bin",
        status=DownloadStatus.RUNNING,
    )
    service._prune_jobs()
    assert "running" in service._jobs
    assert sorted(k for k in service._jobs if k.startswith("done-")) == [
        "done-2",
        "done-3",
        "done-4",
    ]

    await service.shutdown()
    assert service.list_jobs() == []


def test_non_blocking_os_open_and_reveal_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_with_comma = tmp_path / "a, b.mkv"
    file_with_comma.write_bytes(b"x")
    spawned: list[tuple[list[str], dict[str, object]]] = []

    def _fake_popen(cmd: list[str], **kwargs: object) -> object:
        spawned.append((cmd, dict(kwargs)))
        return object()

    monkeypatch.setattr(ds.subprocess, "Popen", _fake_popen)

    no_win = 0x08000000
    new_group = 0x00000200
    detached = 0x00000008
    monkeypatch.setattr(ds.subprocess, "CREATE_NO_WINDOW", no_win, raising=False)
    monkeypatch.setattr(ds.subprocess, "CREATE_NEW_PROCESS_GROUP", new_group, raising=False)
    monkeypatch.setattr(ds.sys, "platform", "win32")
    _real_open_in_file_manager(file_with_comma)
    assert spawned[-1][0] == ["explorer", "/select,", str(file_with_comma.resolve())]
    assert spawned[-1][1]["creationflags"] == (no_win | new_group)
    assert (int(spawned[-1][1]["creationflags"]) & detached) == 0  # type: ignore[arg-type]
    assert "startupinfo" not in spawned[-1][1]

    monkeypatch.setattr(ds.sys, "platform", "darwin")
    _real_open_in_file_manager(file_with_comma)
    assert spawned[-1][0] == ["open", "-R", "--", str(file_with_comma.resolve())]
    assert spawned[-1][1].get("start_new_session") is True
    assert "creationflags" not in spawned[-1][1]
    _real_open_with_default_app(file_with_comma)
    assert spawned[-1][0] == ["open", "--", str(file_with_comma.resolve())]

    monkeypatch.setattr(ds.sys, "platform", "linux")
    _real_open_in_file_manager(file_with_comma)
    assert spawned[-1][0] == ["xdg-open", str(file_with_comma.resolve().parent)]
    assert spawned[-1][1].get("start_new_session") is True
    assert "creationflags" not in spawned[-1][1]
    _real_open_with_default_app(file_with_comma)
    assert spawned[-1][0] == ["xdg-open", str(file_with_comma.resolve())]


@pytest.mark.asyncio
async def test_cancel_before_task_starts_cleans_up_placeholder(tmp_path: Path) -> None:
    service = DownloadService(
        reader=_FakeReader(None),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
        settings_service=_FakeSettingsService(tmp_path),  # type: ignore[arg-type]
    )
    job = await service.start(1, 2, "queued.bin")
    task = service._tasks[job.id]
    assert job.dest_path.exists()
    # Cancel immediately before _run enters its try/except block.
    assert service.cancel(job.id) is True
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not job.dest_path.exists()


@pytest.mark.asyncio
async def test_extensionless_download_infers_extension_from_mime(tmp_path: Path) -> None:
    from types import SimpleNamespace

    seen_dests: list[Path] = []

    class _PhotoReader:
        async def resolve_message(self, chat_id: int, message_id: int) -> SimpleNamespace:
            return SimpleNamespace(mime_type="image/jpeg")

        async def download_file(
            self,
            chat_id: int,
            message_id: int,
            dest: Path,
            progress_cb: object | None = None,
        ) -> Path:
            seen_dests.append(dest)
            dest.write_bytes(b"\xff\xd8\xff")
            return dest

    service = DownloadService(
        reader=_PhotoReader(),  # type: ignore[arg-type]
        settings=Settings(data_dir=tmp_path),
        settings_service=_FakeSettingsService(tmp_path),  # type: ignore[arg-type]
    )
    job = await service.start(10, 20, None)
    await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    assert job.status is DownloadStatus.DONE
    assert job.dest_path.suffix == ".jpg"
    assert job.dest_path.exists()
    assert seen_dests == [job.dest_path]
    # Extensionless 0-byte placeholder was cleaned up.
    assert not (tmp_path / "10_20").exists()


def test_remove_and_clear_finished_jobs(tmp_path: Path) -> None:
    from corbula.services.download_service import DownloadActiveError

    service = _service(tmp_path)
    service._jobs["active"] = DownloadJob(
        id="active",
        chat_id=1,
        message_id=1,
        dest_path=tmp_path / "a.bin",
        status=DownloadStatus.RUNNING,
    )
    service._jobs["done"] = DownloadJob(
        id="done",
        chat_id=1,
        message_id=2,
        dest_path=tmp_path / "b.bin",
        status=DownloadStatus.DONE,
    )
    service._jobs["err"] = DownloadJob(
        id="err",
        chat_id=1,
        message_id=3,
        dest_path=tmp_path / "c.bin",
        status=DownloadStatus.ERROR,
    )

    assert service.remove("missing") is False
    with pytest.raises(DownloadActiveError):
        service.remove("active")
    assert service.remove("done") is True
    assert service.clear_finished() == 1
    assert [j.id for j in service.list_jobs()] == ["active"]
