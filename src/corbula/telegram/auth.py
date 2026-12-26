"""Phone → code → 2FA login state machine."""

from __future__ import annotations

import contextlib
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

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

from ..config import redact_phone
from ..services.security_service import SecurityService
from ..services.settings_service import SettingsService
from .client import CredentialsNotConfiguredError, TelegramClientManager, get_client_manager

if TYPE_CHECKING:
    from .readers import TelegramReader

logger = logging.getLogger(__name__)


class AuthState(StrEnum):
    LOGGED_OUT = "logged_out"
    AWAITING_CODE = "awaiting_code"
    AWAITING_PASSWORD = "awaiting_password"  # noqa: S105 (auth-state name, not a secret)
    LOGGED_IN = "logged_in"


class AuthError(Exception):
    """User-facing auth failure."""


class AuthRateLimitError(AuthError):
    """Raised when Telegram rate-limits an auth attempt."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"Too many attempts — try again in {self.retry_after}s.")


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
        security_service: SecurityService | None = None,
        reader: TelegramReader | None = None,
        on_revoke: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._manager = manager or get_client_manager()
        self._settings_service = settings_service or SettingsService()
        self._security_service = security_service
        self._reader = reader
        self._on_revoke = on_revoke
        self._pending: _PendingLogin | None = None
        self._awaiting_password: bool = False

    async def status(self) -> AuthState:
        try:
            client = await self._manager.get()
        except CredentialsNotConfiguredError:
            return AuthState.LOGGED_OUT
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

    async def _clear_local_session(self) -> None:
        clear = getattr(self._manager, "clear_session", None)
        if callable(clear):
            await clear()
        else:
            await self._manager.disconnect()

    async def _revoke_local(self) -> None:
        if self._on_revoke is not None:
            with contextlib.suppress(Exception):
                await self._on_revoke()
        with contextlib.suppress(Exception):
            client = await self._manager.get()
            await client.log_out()
        await self._clear_local_session()
        await self._settings_service.clear_login_timestamp()
        if self._reader is not None:
            self._reader.clear_cache()
            await self._reader.clear_persistent_cache()
        if self._security_service is not None:
            await self._security_service.reset()
        self._pending = None
        self._awaiting_password = False

    async def start(self, phone: str) -> AuthState:
        if not phone.startswith("+") or not phone[1:].isdigit():
            raise AuthError("Phone must be in E.164 format, e.g. +15551234567")
        try:
            client = await self._manager.get()
            sent = await client.send_code_request(phone)
        except CredentialsNotConfiguredError as exc:
            raise AuthError("Telegram API credentials not configured.") from exc
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise AuthRateLimitError(math.ceil(exc.seconds)) from exc
        except PhoneNumberInvalidError as exc:
            raise AuthError("Invalid phone number.") from exc
        except PhoneNumberBannedError as exc:
            raise AuthError("This phone number is banned by Telegram.") from exc
        except PhoneNumberFloodError as exc:
            raise AuthError("Too many code requests for this phone number.") from exc
        except ApiIdInvalidError as exc:
            raise AuthError("Invalid Telegram API ID or API hash.") from exc
        self._pending = _PendingLogin(phone=phone, phone_code_hash=sent.phone_code_hash)
        self._awaiting_password = False
        logger.info("Sent login code to %s", redact_phone(phone))
        return AuthState.AWAITING_CODE

    async def submit_code(self, code: str) -> AuthState:
        if self._pending is None:
            raise AuthError("No login in progress; call start() first.")
        try:
            client = await self._manager.get()
            await client.sign_in(
                phone=self._pending.phone,
                code=code,
                phone_code_hash=self._pending.phone_code_hash,
            )
        except CredentialsNotConfiguredError as exc:
            raise AuthError("Telegram API credentials not configured.") from exc
        except SessionPasswordNeededError:
            self._awaiting_password = True
            self._pending = None
            return AuthState.AWAITING_PASSWORD
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise AuthRateLimitError(math.ceil(exc.seconds)) from exc
        except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
            raise AuthError("Invalid or expired code.") from exc
        self._pending = None
        self._awaiting_password = False
        await self._settings_service.mark_login()
        return AuthState.LOGGED_IN

    async def submit_password(self, password: str) -> AuthState:
        if not self._awaiting_password:
            raise AuthError("No 2FA challenge pending; restart the login flow.")
        try:
            client = await self._manager.get()
            await client.sign_in(password=password)
        except CredentialsNotConfiguredError as exc:
            raise AuthError("Telegram API credentials not configured.") from exc
        except FloodWaitError as exc:
            self._manager.flood_gate.note(exc.seconds)
            raise AuthRateLimitError(math.ceil(exc.seconds)) from exc
        except PasswordHashInvalidError as exc:
            raise AuthError("Invalid 2FA password.") from exc
        self._pending = None
        self._awaiting_password = False
        await self._settings_service.mark_login()
        return AuthState.LOGGED_IN

    async def logout(self) -> AuthState:
        """Revoke the session server-side and disconnect locally."""
        try:
            client = await self._manager.get()
            await client.log_out()
        except (AuthKeyUnregisteredError, CredentialsNotConfiguredError, OSError, TimeoutError):
            logger.warning("Server-side logout skipped (offline or already revoked)", exc_info=True)
        except Exception:
            logger.warning("Server-side logout failed; continuing local cleanup", exc_info=True)
        finally:
            await self._clear_local_session()
            await self._settings_service.clear_login_timestamp()
            self._pending = None
            self._awaiting_password = False
        return AuthState.LOGGED_OUT
