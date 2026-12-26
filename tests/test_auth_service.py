"""Unit tests for AuthService error mapping, missing credentials, and offline logout."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from telethon.errors import (
    ApiIdInvalidError,
    AuthKeyUnregisteredError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberFloodError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from corbula.telegram.auth import AuthError, AuthRateLimitError, AuthService, AuthState
from corbula.telegram.client import CredentialsNotConfiguredError, FloodGate

pytestmark = pytest.mark.asyncio


class _FakeSettingsService:
    def __init__(self) -> None:
        self.marked = 0
        self.cleared = 0

    async def get_auth_persistence(self) -> SimpleNamespace:
        return SimpleNamespace(days=0, last_login_iso=None)

    async def mark_login(self) -> None:
        self.marked += 1

    async def clear_login_timestamp(self) -> None:
        self.cleared += 1


class _FakeClient:
    def __init__(self) -> None:
        self.authorized = False
        self.send_code_exc: Exception | None = None
        self.sign_in_exc: Exception | None = None
        self.logout_exc: Exception | None = None

    async def is_user_authorized(self) -> bool:
        return self.authorized

    async def send_code_request(self, _phone: str) -> SimpleNamespace:
        if self.send_code_exc is not None:
            raise self.send_code_exc
        return SimpleNamespace(phone_code_hash="hash-123")

    async def sign_in(self, **_kwargs: Any) -> None:
        if self.sign_in_exc is not None:
            raise self.sign_in_exc

    async def log_out(self) -> None:
        if self.logout_exc is not None:
            raise self.logout_exc


class _FakeManager:
    def __init__(self, client: _FakeClient | None = None, *, missing_creds: bool = False) -> None:
        self._client = client or _FakeClient()
        self._missing_creds = missing_creds
        self.flood_gate = FloodGate()
        self.disconnected = 0
        self.session_cleared = 0

    async def get(self) -> _FakeClient:
        if self._missing_creds:
            raise CredentialsNotConfiguredError("missing")
        return self._client

    async def disconnect(self) -> None:
        self.disconnected += 1

    async def clear_session(self) -> None:
        self.disconnected += 1
        self.session_cleared += 1


async def test_status_returns_logged_out_when_credentials_missing() -> None:
    auth = AuthService(
        manager=_FakeManager(missing_creds=True),  # type: ignore[arg-type]
        settings_service=_FakeSettingsService(),  # type: ignore[arg-type]
    )
    assert await auth.status() is AuthState.LOGGED_OUT
    with pytest.raises(AuthError, match="credentials"):
        await auth.start("+15551234567")


@pytest.mark.parametrize(
    ("exc", "expected_cls"),
    [
        (PhoneNumberInvalidError(request=None), AuthError),
        (PhoneNumberBannedError(request=None), AuthError),
        (PhoneNumberFloodError(request=None), AuthError),
        (ApiIdInvalidError(request=None), AuthError),
        (FloodWaitError(request=None, capture=42), AuthRateLimitError),
    ],
)
async def test_start_maps_telethon_errors(exc: Exception, expected_cls: type[Exception]) -> None:
    client = _FakeClient()
    client.send_code_exc = exc
    mgr = _FakeManager(client)
    auth = AuthService(
        manager=mgr,  # type: ignore[arg-type]
        settings_service=_FakeSettingsService(),  # type: ignore[arg-type]
    )

    with pytest.raises(expected_cls) as info:
        await auth.start("+15551234567")
    if isinstance(info.value, AuthRateLimitError):
        assert info.value.retry_after == 42
        assert mgr.flood_gate._until > 0.0


async def test_code_and_password_map_errors_and_complete_login() -> None:
    client = _FakeClient()
    settings = _FakeSettingsService()
    mgr = _FakeManager(client)
    auth = AuthService(manager=mgr, settings_service=settings)  # type: ignore[arg-type]

    assert await auth.start("+15551234567") is AuthState.AWAITING_CODE

    client.sign_in_exc = PhoneCodeInvalidError(request=None)
    with pytest.raises(AuthError, match="Invalid or expired code"):
        await auth.submit_code("00000")

    client.sign_in_exc = PhoneCodeExpiredError(request=None)
    with pytest.raises(AuthError, match="Invalid or expired code"):
        await auth.submit_code("00000")

    client.sign_in_exc = FloodWaitError(request=None, capture=15)
    with pytest.raises(AuthRateLimitError) as rl:
        await auth.submit_code("00000")
    assert rl.value.retry_after == 15

    client.sign_in_exc = SessionPasswordNeededError(request=None)
    assert await auth.submit_code("12345") is AuthState.AWAITING_PASSWORD

    client.sign_in_exc = PasswordHashInvalidError(request=None)
    with pytest.raises(AuthError, match="2FA"):
        await auth.submit_password("wrong")

    client.sign_in_exc = FloodWaitError(request=None, capture=9)
    with pytest.raises(AuthRateLimitError) as rl2:
        await auth.submit_password("wrong")
    assert rl2.value.retry_after == 9

    client.sign_in_exc = None
    assert await auth.submit_password("right") is AuthState.LOGGED_IN
    assert settings.marked == 1


@pytest.mark.parametrize(
    "exc",
    [AuthKeyUnregisteredError(request=None), OSError("network offline"), RuntimeError("other")],
)
async def test_logout_suppresses_remote_errors_and_cleans_up_locally(exc: Exception) -> None:
    client = _FakeClient()
    client.logout_exc = exc
    settings = _FakeSettingsService()
    mgr = _FakeManager(client)
    auth = AuthService(manager=mgr, settings_service=settings)  # type: ignore[arg-type]
    assert await auth.start("+15551234567") is AuthState.AWAITING_CODE

    state = await auth.logout()

    assert state is AuthState.LOGGED_OUT
    assert mgr.disconnected == 1
    assert mgr.session_cleared == 1
    assert settings.cleared == 1
    assert auth._pending is None
    assert auth._awaiting_password is False


async def test_expired_session_revoke_clears_reader_caches() -> None:
    class _ExpiredSettings(_FakeSettingsService):
        async def get_auth_persistence(self) -> SimpleNamespace:
            return SimpleNamespace(days=1, last_login_iso="2020-01-01T00:00:00+00:00")

    class _FakeReaderCache:
        def __init__(self) -> None:
            self.mem_cleared = 0
            self.l2_cleared = 0

        def clear_cache(self) -> None:
            self.mem_cleared += 1

        async def clear_persistent_cache(self) -> None:
            self.l2_cleared += 1

    client = _FakeClient()
    client.authorized = True
    mgr = _FakeManager(client)
    reader_cache = _FakeReaderCache()
    revoked = 0

    async def _on_revoke() -> None:
        nonlocal revoked
        revoked += 1

    auth = AuthService(
        manager=mgr,  # type: ignore[arg-type]
        settings_service=_ExpiredSettings(),  # type: ignore[arg-type]
        reader=reader_cache,  # type: ignore[arg-type]
        on_revoke=_on_revoke,
    )

    assert await auth.status() is AuthState.LOGGED_OUT
    assert revoked == 1
    assert reader_cache.mem_cleared == 1
    assert reader_cache.l2_cleared == 1
