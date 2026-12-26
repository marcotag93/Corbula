"""HTTP tests for /api/v1/mount endpoints with a fake MountService (no real mount)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import get_mount_service, get_security_service
from corbula.api.v1 import mount as mount_router
from corbula.mount.service import (
    MountLoopUnavailableError,
    MountNotAvailableError,
    MountStartTimeoutError,
    MountStatus,
)


class _FakeMountService:
    def __init__(self) -> None:
        self.mounted = False
        self.mountpoint: str | None = None
        self.default_target = "T:"
        self.active_flag = False
        self.pending_notices: list[str] = ["No upload channel bound"]
        self.error_on_mount: Exception | None = None

    def status(self) -> MountStatus:
        return MountStatus(available=True, mounted=self.mounted, mountpoint=self.mountpoint)

    async def default_mountpoint(self) -> str:
        return self.default_target

    def notices(self) -> list[str]:
        out = list(self.pending_notices)
        self.pending_notices.clear()
        return out

    def active(self) -> bool:
        return self.active_flag

    async def mount(self, drive: str | None = None) -> MountStatus:
        if self.error_on_mount is not None:
            raise self.error_on_mount
        self.mounted = True
        self.mountpoint = drive or self.default_target
        return self.status()

    async def unmount(self) -> MountStatus:
        self.mounted = False
        self.mountpoint = None
        return self.status()


class _FakeSecurityService:
    def __init__(self) -> None:
        self.locked = False

    async def is_locked(self) -> bool:
        return self.locked


@pytest.fixture
def mount_env() -> Iterator[tuple[TestClient, _FakeMountService]]:
    svc = _FakeMountService()
    sec = _FakeSecurityService()
    app = FastAPI()
    app.include_router(mount_router.router, prefix="/api/v1")
    app.dependency_overrides[get_mount_service] = lambda: svc
    app.dependency_overrides[get_security_service] = lambda: sec
    app.state.fake_security = sec
    with TestClient(app) as client:
        yield client, svc


def test_mount_status_notices_activity_and_lifecycle(
    mount_env: tuple[TestClient, _FakeMountService],
) -> None:
    client, svc = mount_env

    r = client.get("/api/v1/mount")
    assert r.status_code == 200
    assert r.json() == {
        "available": True,
        "mounted": False,
        "mountpoint": None,
        "default_mountpoint": "T:",
    }

    assert client.get("/api/v1/mount/notices").json() == {"notices": ["No upload channel bound"]}
    assert client.get("/api/v1/mount/notices").json() == {"notices": []}

    assert client.get("/api/v1/mount/activity").json() == {"active": False}
    svc.active_flag = True
    assert client.get("/api/v1/mount/activity").json() == {"active": True}

    r = client.post("/api/v1/mount", json={"drive": "W:"})
    assert r.status_code == 200
    assert r.json()["mounted"] is True
    assert r.json()["mountpoint"] == "W:"

    r = client.delete("/api/v1/mount")
    assert r.status_code == 200
    assert r.json()["mounted"] is False
    assert r.json()["mountpoint"] is None


@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (MountNotAvailableError(), 503),
        (MountLoopUnavailableError(), 503),
        (MountStartTimeoutError(), 503),
        (ValueError("bad drive"), 400),
        (OSError("busy"), 400),
    ],
)
def test_mount_errors_map_to_expected_http_status(
    mount_env: tuple[TestClient, _FakeMountService],
    exc: Exception,
    expected_status: int,
) -> None:
    client, svc = mount_env
    svc.error_on_mount = exc
    r = client.post("/api/v1/mount", json={"drive": "W:"})
    assert r.status_code == expected_status


def test_mount_start_and_notices_blocked_while_locked(
    mount_env: tuple[TestClient, _FakeMountService],
) -> None:
    client, _ = mount_env
    client.app.state.fake_security.locked = True  # type: ignore[union-attr]

    assert client.post("/api/v1/mount", json={"drive": "W:"}).status_code == 423
    assert client.get("/api/v1/mount/notices").status_code == 423
    # Status, activity, and unmount stay reachable while locked.
    assert client.get("/api/v1/mount").status_code == 200
    assert client.get("/api/v1/mount/activity").status_code == 200
    assert client.delete("/api/v1/mount").status_code == 200
