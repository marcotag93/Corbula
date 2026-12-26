"""HTTP tests for /api/v1/downloads endpoints with a fake DownloadService."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import get_download_service, get_upload_service
from corbula.api.v1 import downloads as downloads_router
from corbula.services.download_service import (
    DownloadActiveError,
    DownloadJob,
    DownloadStatus,
    LocalFileDTO,
)
from corbula.services.upload_service import UploadActiveError, UploadJob, UploadStatus


class _FakeDownloadService:
    def __init__(self) -> None:
        self.jobs: dict[str, DownloadJob] = {}
        self.files: list[LocalFileDTO] = [
            LocalFileDTO(name="clip.mp4", size=128, mtime_iso="2026-01-01T12:00:00")
        ]
        self.existing_local: set[str] = {"clip.mp4"}
        self.openable_jobs: set[str] = set()

    async def start(
        self, chat_id: int, message_id: int, file_name: str | None = None
    ) -> DownloadJob:
        job = DownloadJob(
            id="job-1",
            chat_id=chat_id,
            message_id=message_id,
            dest_path=Path("/downloads") / (file_name or "file.bin"),
            status=DownloadStatus.RUNNING,
            received=10,
            total=100,
        )
        self.jobs[job.id] = job
        return job

    def list_jobs(self) -> list[DownloadJob]:
        return list(self.jobs.values())

    def get(self, job_id: str) -> DownloadJob | None:
        return self.jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        job.status = DownloadStatus.CANCELLED
        return True

    def remove(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        if job.status in (DownloadStatus.QUEUED, DownloadStatus.RUNNING):
            raise DownloadActiveError("Cannot remove an active download")
        self.jobs.pop(job_id, None)
        return True

    def clear_finished(self) -> int:
        done = [
            jid
            for jid, j in self.jobs.items()
            if j.status not in (DownloadStatus.QUEUED, DownloadStatus.RUNNING)
        ]
        for jid in done:
            self.jobs.pop(jid, None)
        return len(done)

    def reveal(self, job_id: str) -> Path | None:
        job = self.jobs.get(job_id)
        return job.dest_path if job else None

    def open_file(self, job_id: str) -> Path | None:
        if job_id not in self.openable_jobs:
            return None
        return self.jobs[job_id].dest_path

    async def list_files(self) -> list[LocalFileDTO]:
        return list(self.files)

    async def open_local(self, name: str) -> Path | None:
        return Path("/downloads") / name if name in self.existing_local else None

    async def reveal_local(self, name: str) -> Path | None:
        return Path("/downloads") / name if name in self.existing_local else None


class _FakeUploadService:
    def __init__(self) -> None:
        self.jobs: dict[str, UploadJob] = {}

    def list_jobs(self) -> list[UploadJob]:
        return list(self.jobs.values())

    def active_mount_uploads(self) -> int:
        return sum(
            1
            for j in self.jobs.values()
            if j.source == "mount" and j.status in (UploadStatus.QUEUED, UploadStatus.RUNNING)
        )

    def cancel(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        job.status = UploadStatus.CANCELLED
        return True

    def remove(self, job_id: str) -> bool:
        job = self.jobs.get(job_id)
        if job is None:
            return False
        if job.status in (UploadStatus.QUEUED, UploadStatus.RUNNING):
            raise UploadActiveError("Cannot remove an active upload")
        self.jobs.pop(job_id, None)
        return True

    def clear_finished(self) -> int:
        done = [
            jid
            for jid, j in self.jobs.items()
            if j.status not in (UploadStatus.QUEUED, UploadStatus.RUNNING)
        ]
        for jid in done:
            self.jobs.pop(jid, None)
        return len(done)


@pytest.fixture
def downloads_env() -> Iterator[tuple[TestClient, _FakeDownloadService]]:
    svc = _FakeDownloadService()
    up = _FakeUploadService()
    app = FastAPI()
    app.include_router(downloads_router.router, prefix="/api/v1")
    app.dependency_overrides[get_download_service] = lambda: svc
    app.dependency_overrides[get_upload_service] = lambda: up
    app.state.fake_uploads = up
    with TestClient(app) as client:
        yield client, svc


def test_download_job_lifecycle_endpoints(
    downloads_env: tuple[TestClient, _FakeDownloadService],
) -> None:
    client, svc = downloads_env

    r = client.post(
        "/api/v1/downloads",
        json={"chat_id": 10, "message_id": 20, "file_name": "movie.mkv"},
    )
    assert r.status_code == 202
    assert r.json()["id"] == "job-1"

    r = client.get("/api/v1/downloads")
    assert r.status_code == 200
    assert [j["id"] for j in r.json()] == ["job-1"]

    assert client.get("/api/v1/downloads/job-1").status_code == 200
    assert client.get("/api/v1/downloads/missing").status_code == 404

    assert client.post("/api/v1/downloads/job-1/reveal").status_code == 204
    assert client.post("/api/v1/downloads/missing/reveal").status_code == 404

    assert client.post("/api/v1/downloads/job-1/open").status_code == 404
    svc.openable_jobs.add("job-1")
    assert client.post("/api/v1/downloads/job-1/open").status_code == 204

    assert client.post("/api/v1/downloads/job-1/cancel").status_code == 204
    assert client.post("/api/v1/downloads/missing/cancel").status_code == 404


def test_downloaded_files_endpoints(
    downloads_env: tuple[TestClient, _FakeDownloadService],
) -> None:
    client, _ = downloads_env

    r = client.get("/api/v1/downloads/files")
    assert r.status_code == 200
    assert r.json() == [{"name": "clip.mp4", "size": 128, "mtime_iso": "2026-01-01T12:00:00"}]

    assert client.post("/api/v1/downloads/files/open", json={"name": "clip.mp4"}).status_code == 204
    assert client.post("/api/v1/downloads/files/open", json={"name": "nope.mp4"}).status_code == 404

    assert (
        client.post("/api/v1/downloads/files/reveal", json={"name": "clip.mp4"}).status_code == 204
    )
    assert (
        client.post("/api/v1/downloads/files/reveal", json={"name": "nope.mp4"}).status_code == 404
    )


def test_unified_transfer_queue_and_cleanup_endpoints(
    downloads_env: tuple[TestClient, _FakeDownloadService],
) -> None:
    client, svc = downloads_env
    uploads: _FakeUploadService = client.app.state.fake_uploads  # type: ignore[union-attr]

    svc.jobs["dl-active"] = DownloadJob(
        id="dl-active",
        chat_id=1,
        message_id=2,
        dest_path=Path("/downloads/a.mkv"),
        status=DownloadStatus.RUNNING,
        received=50,
        total=200,
        speed_bps=1024,
        created_at=100.0,
    )
    svc.jobs["dl-done"] = DownloadJob(
        id="dl-done",
        chat_id=1,
        message_id=3,
        dest_path=Path("/downloads/b.jpg"),
        status=DownloadStatus.DONE,
        received=10,
        total=10,
        created_at=200.0,
    )
    uploads.jobs["up-mount"] = UploadJob(
        id="up-mount",
        folder_id=5,
        file_name="from-drive.mp4",
        source="mount",
        status=UploadStatus.RUNNING,
        sent=300,
        total=1000,
        speed_bps=2048,
        created_at=150.0,
    )
    uploads.jobs["up-done"] = UploadJob(
        id="up-done",
        folder_id=5,
        file_name="done.txt",
        source="gui",
        status=UploadStatus.DONE,
        sent=12,
        total=12,
        created_at=50.0,
    )

    r = client.get("/api/v1/downloads/transfers")
    assert r.status_code == 200
    data = r.json()
    assert data["active_count"] == 2
    assert data["mount_uploads_active"] == 1
    # Active items sort ahead of finished ones, newest first within each group.
    assert [item["id"] for item in data["items"]] == [
        "up-mount",
        "dl-active",
        "dl-done",
        "up-done",
    ]
    assert data["items"][0]["direction"] == "upload"
    assert data["items"][0]["source"] == "mount"
    assert data["items"][0]["speed_bps"] == 2048

    # Deleting active transfers returns 409; unknown returns 404; finished returns 204.
    assert client.delete("/api/v1/downloads/dl-active").status_code == 409
    assert client.delete("/api/v1/downloads/missing").status_code == 404
    assert client.delete("/api/v1/downloads/dl-done").status_code == 204

    assert client.delete("/api/v1/downloads/uploads/up-mount").status_code == 409
    assert client.delete("/api/v1/downloads/uploads/missing").status_code == 404
    assert client.post("/api/v1/downloads/uploads/missing/cancel").status_code == 404
    assert client.post("/api/v1/downloads/uploads/up-mount/cancel").status_code == 204
    assert client.delete("/api/v1/downloads/uploads/up-mount").status_code == 204

    svc.jobs["dl-active"].status = DownloadStatus.DONE
    r = client.delete("/api/v1/downloads/transfers/finished")
    assert r.status_code == 200
    assert r.json() == {"removed": 2}
    assert client.get("/api/v1/downloads/transfers").json()["items"] == []
