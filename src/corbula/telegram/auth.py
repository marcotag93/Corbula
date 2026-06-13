"""Phone → code → 2FA login state machine."""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from telethon.errors import (
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)

from ..config import redact_phone
from ..services.settings_service import SettingsService
from .client import TelegramClientManager, get_client_manager

logger = logging.getLogger(__name__)


class AuthState(StrEnum):
    LOGGED_OUT = "logged_out"
    AWAITING_CODE = "awaiting_code"
    AWAITING_PASSWORD = "awaiting_password"  # noqa: S105 (auth-state name, not a secret)
    LOGGED_IN = "logged_in"


class AuthError(Exception):
    """User-facing auth failure."""


@dataclass(slots=True)
class _PendingLogin:
    phone: str
    phone_code_hash: str


class AuthService:
    """Drives the login flow for a single user account."""

    def __init__(
        self,
        manager: TelegramClientManager | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._manager = manager or get_client_manager()
        self._settings_service = settings_service or SettingsService()
        self._pending: _PendingLogin | None = None
        self._awaiting_password: bool = False

    async def status(self) -> AuthState:
        client = await self._manager.get()
        if await client.is_user_authorized():
            if await self._session_expired():
                logger.info("Stored session exceeded max age — revoking")
                await self._revoke_local()
                return AuthState.LOGGED_OUT
            self._pending = None
            self._awaiting_password = False
            return AuthState.LOGGED_IN
        if self._awaiting_password:
            return AuthState.AWAITING_PASSWORD
        if self._pending is not None:
            return AuthState.AWAITING_CODE
        return AuthState.LOGGED_OUT

    async def _session_expired(self) -> bool:
        view = await self._settings_service.get_auth_persistence()
        if view.days <= 0:
            return False
        if view.last_login_iso is None:
            await self._settings_service.mark_login()
            return False
        try:
            stamp = datetime.fromisoformat(view.last_login_iso)
        except ValueError:
            await self._settings_service.mark_login()
            return False
        return datetime.now(UTC) - stamp > timedelta(days=view.days)

    async def _revoke_local(self) -> None:
        client = await self._manager.get()
        with contextlib.suppress(Exception):
            await client.log_out()
        await self._manager.disconnect()
        await self._settings_service.clear_login_timestamp()
        self._pending = None
        self._awaiting_password = False

    async def start(self, phone: str) -> AuthState:
        if not phone.startswith("+") or not phone[1:].isdigit():
            raise AuthError("Phone must be in E.164 format, e.g. +15551234567")
        client = await self._manager.get()
        sent = await client.send_code_request(phone)
        self._pending = _PendingLogin(phone=phone, phone_code_hash=sent.phone_code_hash)
        self._awaiting_password = False
        logger.info("Sent login code to %s", redact_phone(phone))
        return AuthState.AWAITING_CODE

    async def submit_code(self, code: str) -> AuthState:
        if self._pending is None:
            raise AuthError("No login in progress; call start() first.")
        client = await self._manager.get()
        try:
            await client.sign_in(
                phone=self._pending.phone,
                code=code,
                phone_code_hash=self._pending.phone_code_hash,
            )
        except SessionPasswordNeededError:
            self._awaiting_password = True
            self._pending = None
            return AuthState.AWAITING_PASSWORD
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
            raise AuthError("Invalid or expired code.") from exc
        self._pending = None
        self._awaiting_password = False
        await self._settings_service.mark_login()
        return AuthState.LOGGED_IN

    async def submit_password(self, password: str) -> AuthState:
        if not self._awaiting_password:
            raise AuthError("No 2FA challenge pending; restart the login flow.")
        client = await self._manager.get()
        try:
            await client.sign_in(password=password)
        except PasswordHashInvalidError as exc:
            raise AuthError("Invalid 2FA password.") from exc
        self._pending = None
        self._awaiting_password = False
        await self._settings_service.mark_login()
        return AuthState.LOGGED_IN

    async def logout(self) -> AuthState:
        """Revoke the session server-side and disconnect locally."""
        client = await self._manager.get()
        await client.log_out()
        await self._manager.disconnect()
        await self._settings_service.clear_login_timestamp()
        self._pending = None
        self._awaiting_password = False
        return AuthState.LOGGED_OUT
