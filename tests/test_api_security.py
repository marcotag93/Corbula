"""HTTP tests for /api/v1/security endpoints."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import (
    get_auth_service,
    get_mount_service,
    get_security_service,
)
from corbula.api.v1 import security as security_router
from corbula.services.security_service import PasscodeThrottledError, SecurityStatus
from corbula.telegram.auth import AuthState


class _FakeAuthService:
    def __init__(self) -> None:
        self.state = AuthState.LOGGED_OUT

    async def status(self) -> AuthState:
        return self.state


class _FakeMountService:
    def __init__(self) -> None:
        self.unmount_calls = 0

    async def unmount(self) -> None:
        self.unmount_calls += 1


class _FakeSecurityService:
    def __init__(self) -> None:
        self.passcode: str | None = None
        self.timeout_minutes = 0
        self.locked = False
        self.throttle_seconds: float | None = None
        self.force_value_error: str | None = None

    async def is_locked(self) -> bool:
        return self.passcode is not None and self.locked

    async def get_status(self) -> SecurityStatus:
        return SecurityStatus(
            passcode_set=self.passcode is not None,
            lock_timeout_minutes=self.timeout_minutes,
        )

    async def set_passcode(self, passcode: str, current: str | None) -> None:
        if self.throttle_seconds is not None:
            raise PasscodeThrottledError(self.throttle_seconds)
        if self.force_value_error:
            raise ValueError(self.force_value_error)
        if self.passcode is not None and current != self.passcode:
            raise PermissionError("Invalid current passcode")
        self.passcode = passcode

    async def verify_passcode(self, passcode: str) -> bool:
        if self.throttle_seconds is not None:
            raise PasscodeThrottledError(self.throttle_seconds)
        ok = self.passcode is not None and passcode == self.passcode
        if ok:
            self.locked = False
        return ok

    def lock(self) -> None:
        self.locked = True

    async def disable_passcode(self, current: str) -> None:
        if self.throttle_seconds is not None:
            raise PasscodeThrottledError(self.throttle_seconds)
        if self.passcode is not None and current != self.passcode:
            raise PermissionError("Invalid current passcode")
        self.passcode = None

    async def reset(self) -> None:
        self.passcode = None
        self.timeout_minutes = 0
        self.locked = False

    async def set_lock_timeout(self, minutes: int) -> SecurityStatus:
        if self.force_value_error:
            raise ValueError(self.force_value_error)
        self.timeout_minutes = minutes
        return await self.get_status()


@pytest.fixture
def security_env() -> (
    Iterator[tuple[TestClient, _FakeSecurityService, _FakeAuthService, _FakeMountService]]
):
    svc = _FakeSecurityService()
    auth = _FakeAuthService()
    mount = _FakeMountService()
    app = FastAPI()
    app.include_router(security_router.router, prefix="/api/v1")
    app.dependency_overrides[get_security_service] = lambda: svc
    app.dependency_overrides[get_auth_service] = lambda: auth
    app.dependency_overrides[get_mount_service] = lambda: mount
    with TestClient(app) as client:
        yield client, svc, auth, mount


def test_security_passcode_lock_disable_and_reset(
    security_env: tuple[TestClient, _FakeSecurityService, _FakeAuthService, _FakeMountService],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, svc, auth, mount = security_env
    streams_closed: list[bool] = []

    async def _shutdown_streams() -> None:
        streams_closed.append(True)

    monkeypatch.setattr(security_router.media_router, "shutdown_streams", _shutdown_streams)

    assert client.get("/api/v1/security/status").json() == {
        "passcode_set": False,
        "lock_timeout_minutes": 0,
    }

    assert client.post("/api/v1/security/passcode", json={"passcode": "1234"}).status_code == 204
    assert client.get("/api/v1/security/status").json()["passcode_set"] is True

    # Changing passcode requires matching current passcode.
    assert (
        client.post(
            "/api/v1/security/passcode", json={"passcode": "5678", "current": "wrong"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/security/passcode", json={"passcode": "5678", "current": "1234"}
        ).status_code
        == 204
    )

    assert client.post("/api/v1/security/lock").status_code == 204
    assert svc.locked is True
    assert mount.unmount_calls == 1
    assert streams_closed == [True]

    # While locked, lock-timeout cannot be changed.
    assert client.put("/api/v1/security/lock-timeout", json={"minutes": 0}).status_code == 423

    # While logged in, /security/reset is refused.
    auth.state = AuthState.LOGGED_IN
    assert client.post("/api/v1/security/reset").status_code == 403
    assert svc.locked is True
    auth.state = AuthState.LOGGED_OUT

    assert client.post("/api/v1/security/passcode/verify", json={"passcode": "0000"}).json() == {
        "ok": False
    }
    assert client.post("/api/v1/security/passcode/verify", json={"passcode": "5678"}).json() == {
        "ok": True
    }
    assert svc.locked is False

    assert (
        client.post("/api/v1/security/passcode/disable", json={"current": "wrong"}).status_code
        == 403
    )
    assert (
        client.post("/api/v1/security/passcode/disable", json={"current": "5678"}).status_code
        == 204
    )

    assert client.put("/api/v1/security/lock-timeout", json={"minutes": 10}).json() == {
        "passcode_set": False,
        "lock_timeout_minutes": 10,
    }
    assert client.post("/api/v1/security/reset").status_code == 204
    assert client.get("/api/v1/security/status").json()["lock_timeout_minutes"] == 0


def test_security_error_mappings(
    security_env: tuple[TestClient, _FakeSecurityService, _FakeAuthService, _FakeMountService],
) -> None:
    client, svc, _, _ = security_env

    svc.throttle_seconds = 12.1
    for path, body in (
        ("/api/v1/security/passcode/verify", {"passcode": "1234"}),
        ("/api/v1/security/passcode", {"passcode": "1234"}),
        ("/api/v1/security/passcode/disable", {"current": "1234"}),
    ):
        r = client.post(path, json=body)
        assert r.status_code == 429
        assert r.headers["Retry-After"] == "13"

    svc.throttle_seconds = None
    svc.force_value_error = "invalid value"
    assert client.post("/api/v1/security/passcode", json={"passcode": "1234"}).status_code == 400
    assert client.put("/api/v1/security/lock-timeout", json={"minutes": 5}).status_code == 400
