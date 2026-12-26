"""Local app passcode and auto-lock settings.

The passcode is stored only as a salted PBKDF2 verifier in the local
``settings`` table — never in plain text. It gates the desktop UI in the same
way Telegram's passcode lock does and is independent of the Telegram login.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..db.repositories import SettingRepo
from ..db.session import Database, get_database

KEY_PASSCODE = "app_passcode"
KEY_LOCK_TIMEOUT = "app_lock_timeout_minutes"

DEFAULT_LOCK_TIMEOUT_MINUTES = 5
MAX_LOCK_TIMEOUT_MINUTES = 1440
MIN_PASSCODE_LENGTH = 4
_PBKDF2_ITERATIONS = 200_000

# Brute-force throttle on unlock attempts. The first few failures are free; past
# that each failure starts an exponentially growing lockout (capped), so a local
# guesser is slowed.
_VERIFY_FREE_ATTEMPTS = 5
_VERIFY_LOCK_BASE_SECONDS = 5.0
_VERIFY_LOCK_MAX_SECONDS = 300.0


class PasscodeThrottledError(Exception):
    """Raised when unlock attempts are temporarily locked out."""

    def __init__(self, retry_after_seconds: float) -> None:
        super().__init__("Too many passcode attempts")
        self.retry_after_seconds = retry_after_seconds


@dataclass(slots=True, frozen=True)
class SecurityStatus:
    passcode_set: bool
    lock_timeout_minutes: int


class SecurityService:
    def __init__(
        self,
        db: Database | None = None,
        on_unlock: Callable[[], None] | None = None,
    ) -> None:
        self._db = db or get_database()
        self._on_unlock = on_unlock
        self._lock = asyncio.Lock()
        self._unlocked = False
        self._passcode_set: bool | None = None  # memoized to keep is_locked off the DB
        self._verify_failures = 0
        self._verify_locked_until = 0.0

    def _notify_unlock(self) -> None:
        if self._on_unlock is not None:
            self._on_unlock()

    def lock(self) -> None:
        self._unlocked = False

    async def is_locked(self) -> bool:
        """True when a passcode is set and the session has not been unlocked.

        Backs the per-request route gate, so it must stay cheap: the unlocked case
        and a cached passcode-presence both skip the DB. The DB is read once after
        a change (set/disable/reset clear the cache)."""
        if self._unlocked:
            return False
        if self._passcode_set is None:
            async with self._db.session() as session:
                self._passcode_set = bool(await SettingRepo(session).get(KEY_PASSCODE))
        return self._passcode_set

    async def get_status(self) -> SecurityStatus:
        async with self._db.session() as session:
            repo = SettingRepo(session)
            stored = await repo.get(KEY_PASSCODE)
            raw_timeout = await repo.get(KEY_LOCK_TIMEOUT)
        return SecurityStatus(
            passcode_set=bool(stored),
            lock_timeout_minutes=_coerce_timeout(raw_timeout),
        )

    async def _verify_stored(self, stored: str, candidate: str) -> bool:
        """Verify ``candidate`` under the shared throttle off the event loop."""
        remaining = self._verify_locked_until - time.monotonic()
        if remaining > 0:
            raise PasscodeThrottledError(remaining)
        ok = await asyncio.to_thread(_verify, stored, candidate.strip())
        if ok:
            self._clear_throttle()
            return True
        self._register_failure()
        return False

    async def set_passcode(self, new_passcode: str, current: str | None) -> None:
        cleaned = new_passcode.strip()
        if len(cleaned) < MIN_PASSCODE_LENGTH:
            raise ValueError(f"Passcode must be at least {MIN_PASSCODE_LENGTH} characters")
        async with self._lock:
            async with self._db.session() as session:
                stored = await SettingRepo(session).get(KEY_PASSCODE)
            if stored and not await self._verify_stored(stored, current or ""):
                raise PermissionError("Current passcode is incorrect")
            hashed = await asyncio.to_thread(_hash, cleaned)
            async with self._db.session() as session:
                await SettingRepo(session).set(KEY_PASSCODE, hashed)
            self._passcode_set = True
            self._unlocked = True
            self._clear_throttle()

    async def verify_passcode(self, passcode: str) -> bool:
        async with self._lock:
            remaining = self._verify_locked_until - time.monotonic()
            if remaining > 0:
                raise PasscodeThrottledError(remaining)
            async with self._db.session() as session:
                stored = await SettingRepo(session).get(KEY_PASSCODE)
            if stored is None:
                self._register_failure()
                return False
            ok = await self._verify_stored(stored, passcode)
            if ok:
                self._unlocked = True
                self._notify_unlock()
                return True
            return False

    def _clear_throttle(self) -> None:
        self._verify_failures = 0
        self._verify_locked_until = 0.0

    def _register_failure(self) -> None:
        self._verify_failures += 1
        if self._verify_failures < _VERIFY_FREE_ATTEMPTS:
            return
        extra = self._verify_failures - _VERIFY_FREE_ATTEMPTS
        backoff = min(_VERIFY_LOCK_BASE_SECONDS * 2**extra, _VERIFY_LOCK_MAX_SECONDS)
        self._verify_locked_until = time.monotonic() + backoff

    async def disable_passcode(self, current: str) -> None:
        async with self._lock:
            async with self._db.session() as session:
                stored = await SettingRepo(session).get(KEY_PASSCODE)
            if not stored:
                self._passcode_set = False
                return
            if not await self._verify_stored(stored, current):
                raise PermissionError("Current passcode is incorrect")
            async with self._db.session() as session:
                await SettingRepo(session).delete(KEY_PASSCODE)
            self._passcode_set = False
            self._unlocked = True
            self._clear_throttle()
            self._notify_unlock()

    async def reset(self) -> None:
        """Clear the passcode and auto-lock entirely (used on logout)."""
        async with self._lock:
            async with self._db.session() as session:
                repo = SettingRepo(session)
                await repo.delete(KEY_PASSCODE)
                await repo.delete(KEY_LOCK_TIMEOUT)
            self._passcode_set = False
            self._unlocked = True
            self._clear_throttle()

    async def set_lock_timeout(self, minutes: int) -> SecurityStatus:
        if minutes < 0 or minutes > MAX_LOCK_TIMEOUT_MINUTES:
            raise ValueError(f"minutes must be between 0 and {MAX_LOCK_TIMEOUT_MINUTES}")
        async with self._db.session() as session:
            await SettingRepo(session).set(KEY_LOCK_TIMEOUT, str(minutes))
        return await self.get_status()


def _hash(passcode: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", passcode.encode(), salt, _PBKDF2_ITERATIONS)
    return f"{_PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def _verify(stored: str, passcode: str) -> bool:
    try:
        iterations_s, salt_hex, digest_hex = stored.split("$")
        iterations = int(iterations_s)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", passcode.encode(), salt, iterations)
    return hmac.compare_digest(candidate, expected)


def _coerce_timeout(raw: str | None) -> int:
    if raw is None:
        return DEFAULT_LOCK_TIMEOUT_MINUTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_LOCK_TIMEOUT_MINUTES
    return max(0, min(MAX_LOCK_TIMEOUT_MINUTES, value))
