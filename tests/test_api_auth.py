"""HTTP tests for /api/v1/auth endpoints with fake AuthService and SecurityService."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import (
    get_auth_service,
    get_browse_service,
    get_download_service,
    get_mount_service,
    get_reader,
    get_security_service,
    get_storage_service,
    get_sync_service,
    get_upload_service,
)
from corbula.api.v1 import auth as auth_router
from corbula.services.picker_tokens import consume_upload_token, issue_upload_token
from corbula.telegram.auth import AuthError, AuthRateLimitError, AuthState


class _FakeAuthService:
    def __init__(self) -> None:
        self.state = AuthState.LOGGED_OUT
        self.fail_with: str | None = None
        self.rate_limit_seconds: int | None = None
        self.calls: list[tuple[str, str]] = []

    async def status(self) -> AuthState:
        return self.state

    async def start(self, phone: str) -> AuthState:
        self.calls.append(("start", phone))
        if self.rate_limit_seconds is not None:
            raise AuthRateLimitError(self.rate_limit_seconds)
        if self.fail_with:
            raise AuthError(self.fail_with)
        self.state = AuthState.AWAITING_CODE
        return self.state

    async def submit_code(self, code: str) -> AuthState:
        self.calls.append(("code", code))
        if self.rate_limit_seconds is not None:
            raise AuthRateLimitError(self.rate_limit_seconds)
        if self.fail_with:
            raise AuthError(self.fail_with)
        self.state = AuthState.AWAITING_PASSWORD
        return self.state

    async def submit_password(self, password: str) -> AuthState:
        self.calls.append(("password", password))
        if self.rate_limit_seconds is not None:
            raise AuthRateLimitError(self.rate_limit_seconds)
        if self.fail_with:
            raise AuthError(self.fail_with)
        self.state = AuthState.LOGGED_IN
        return self.state

    async def logout(self) -> AuthState:
        self.calls.append(("logout", ""))
        self.state = AuthState.LOGGED_OUT
        return self.state


class _FakeSecurityService:
    def __init__(self) -> None:
        self.reset_count = 0
        self.locked = False

    async def is_locked(self) -> bool:
        return self.locked

    async def reset(self) -> None:
        self.reset_count += 1
        self.locked = False


class _SpyCleanup:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def unmount(self) -> None:
        self.events.append("mount.unmount")

    async def cancel_scheduled(self) -> None:
        self.events.append("sync.cancel_scheduled")

    async def cancel_all(self) -> None:
        self.events.append("downloads.cancel_all")

    def clear_cache(self) -> None:
        self.events.append("clear_cache")

    async def clear_persistent_cache(self) -> None:
        self.events.append("clear_persistent_cache")

    def invalidate(self) -> None:
        self.events.append("storage.invalidate")


@pytest.fixture
def auth_env() -> Iterator[tuple[TestClient, _FakeAuthService, _FakeSecurityService, _SpyCleanup]]:
    auth_svc = _FakeAuthService()
    sec_svc = _FakeSecurityService()
    spy = _SpyCleanup()
    app = FastAPI()
    app.include_router(auth_router.router, prefix="/api/v1")
    app.dependency_overrides[get_auth_service] = lambda: auth_svc
    app.dependency_overrides[get_security_service] = lambda: sec_svc
    app.dependency_overrides[get_mount_service] = lambda: spy
    app.dependency_overrides[get_download_service] = lambda: spy
    app.dependency_overrides[get_reader] = lambda: spy
    app.dependency_overrides[get_browse_service] = lambda: spy
    app.dependency_overrides[get_storage_service] = lambda: spy
    app.dependency_overrides[get_sync_service] = lambda: spy
    app.dependency_overrides[get_upload_service] = lambda: spy
    with TestClient(app) as client:
        yield client, auth_svc, sec_svc, spy


def test_auth_status_and_login_flow(
    auth_env: tuple[TestClient, _FakeAuthService, _FakeSecurityService, _SpyCleanup],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, auth_svc, sec_svc, spy = auth_env
    streams_closed: list[bool] = []

    async def _shutdown_streams() -> None:
        streams_closed.append(True)

    monkeypatch.setattr(auth_router.media_router, "shutdown_streams", _shutdown_streams)
    tok = issue_upload_token(tmp_path / "f.bin")

    assert client.get("/api/v1/auth/status").json() == {"state": "logged_out"}

    r = client.post("/api/v1/auth/start", json={"phone": "+15551234567"})
    assert r.status_code == 200
    assert r.json() == {"state": "awaiting_code"}

    r = client.post("/api/v1/auth/code", json={"code": "12345"})
    assert r.status_code == 200
    assert r.json() == {"state": "awaiting_password"}

    r = client.post("/api/v1/auth/password", json={"password": "secret"})
    assert r.status_code == 200
    assert r.json() == {"state": "logged_in"}

    r = client.post("/api/v1/auth/logout")
    assert r.status_code == 200
    assert r.json() == {"state": "logged_out"}
    assert sec_svc.reset_count == 1
    assert streams_closed == [True]
    assert "sync.cancel_scheduled" in spy.events
    assert "mount.unmount" in spy.events
    assert spy.events.count("downloads.cancel_all") == 2  # upload + downloads
    # Uploads must cancel before unmounting the drive so in-flight mount uploads unwind cleanly.
    assert spy.events.index("downloads.cancel_all") < spy.events.index("mount.unmount")
    assert "storage.invalidate" in spy.events
    assert spy.events.count("clear_cache") == 3  # reader, browse, upload
    assert "clear_persistent_cache" in spy.events
    assert consume_upload_token(tok) is None
    assert [c[0] for c in auth_svc.calls] == ["start", "code", "password", "logout"]


def test_auth_errors_map_to_400_and_rate_limit_to_429(
    auth_env: tuple[TestClient, _FakeAuthService, _FakeSecurityService, _SpyCleanup],
) -> None:
    client, auth_svc, _, _ = auth_env
    auth_svc.fail_with = "bad input"

    for path, body in (
        ("/api/v1/auth/start", {"phone": "+15551234567"}),
        ("/api/v1/auth/code", {"code": "12345"}),
        ("/api/v1/auth/password", {"password": "secret"}),
    ):
        r = client.post(path, json=body)
        assert r.status_code == 400
        assert r.json()["detail"] == "bad input"

    auth_svc.fail_with = None
    auth_svc.rate_limit_seconds = 33
    for path, body in (
        ("/api/v1/auth/start", {"phone": "+15551234567"}),
        ("/api/v1/auth/code", {"code": "12345"}),
        ("/api/v1/auth/password", {"password": "secret"}),
    ):
        r = client.post(path, json=body)
        assert r.status_code == 429
        assert r.headers["retry-after"] == "33"


def test_store_credentials_delegates_to_keyring_and_blocks_when_locked_logged_in(
    auth_env: tuple[TestClient, _FakeAuthService, _FakeSecurityService, _SpyCleanup],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, auth_svc, sec_svc, _ = auth_env
    stored: list[tuple[int, str]] = []
    monkeypatch.setattr(
        auth_router.TelegramCredentials,
        "store",
        lambda api_id, api_hash: stored.append((api_id, api_hash)),
    )

    r = client.post(
        "/api/v1/auth/credentials",
        json={"api_id": 12345, "api_hash": "a" * 32},
    )
    assert r.status_code == 204
    assert stored == [(12345, "a" * 32)]

    # Signed-in & locked -> credentials overwrite and logout are both rejected (423).
    auth_svc.state = AuthState.LOGGED_IN
    sec_svc.locked = True
    assert (
        client.post(
            "/api/v1/auth/credentials",
            json={"api_id": 99999, "api_hash": "b" * 32},
        ).status_code
        == 423
    )
    assert client.post("/api/v1/auth/logout").status_code == 423
    assert stored == [(12345, "a" * 32)]

    # Locked + offline status failure must fail closed with 423 when creds exist.
    async def _offline_status() -> AuthState:
        raise OSError("network unreachable")

    monkeypatch.setattr(auth_svc, "status", _offline_status)
    monkeypatch.setattr(auth_router.TelegramCredentials, "load", lambda: (12345, "a" * 32))
    assert (
        client.post(
            "/api/v1/auth/credentials",
            json={"api_id": 99999, "api_hash": "b" * 32},
        ).status_code
        == 423
    )
    assert stored == [(12345, "a" * 32)]
