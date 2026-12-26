"""Process-local single-use path tokens issued by native OS file dialogs.

Prevents the HTTP API from accepting arbitrary caller-supplied filesystem paths:
the desktop launcher's native picker registers a short-lived token for the user's
chosen file, and the upload endpoint redeems and consumes it once.
"""

from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path

_DEFAULT_TTL_SECONDS = 60.0
_MAX_TOKENS = 64


class PickerTokenStore:
    """Thread-safe in-memory store of expiring single-use file tokens."""

    def __init__(
        self,
        *,
        ttl_seconds: float = _DEFAULT_TTL_SECONDS,
        max_tokens: int = _MAX_TOKENS,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_tokens = max_tokens
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, Path]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [tok for tok, (expires_at, _) in self._entries.items() if expires_at <= now]
        for tok in expired:
            del self._entries[tok]

    def issue(self, path: Path) -> str:
        """Register ``path`` and return a fresh opaque single-use token."""
        resolved = path.expanduser().resolve(strict=False)
        now = time.monotonic()
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_locked(now)
            while len(self._entries) >= self._max_tokens:
                del self._entries[next(iter(self._entries))]
            self._entries[token] = (now + self._ttl_seconds, resolved)
        return token

    def consume(self, token: str) -> Path | None:
        """Redeem and remove ``token``; returns ``None`` if unknown or expired."""
        if not token:
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            entry = self._entries.pop(token, None)
        if entry is None:
            return None
        expires_at, path = entry
        return path if expires_at > now else None

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


upload_tokens = PickerTokenStore()


def issue_upload_token(path: Path) -> str:
    return upload_tokens.issue(path)


def consume_upload_token(token: str) -> Path | None:
    return upload_tokens.consume(token)
