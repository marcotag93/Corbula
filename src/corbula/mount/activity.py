"""Last-read activity stamp for the mounted drive.

The GUI auto-lock unmounts the drive (so a locked session leaves nothing readable
in Explorer) and re-mounts on unlock. To avoid yanking the drive out from under an
actively-watched file, a mount read stamps the time here and the auto-lock timer
treats recent drive I/O as activity.
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_last_read: float = 0.0
_last_write: float = 0.0
_active_uploads: int = 0


def note_read() -> None:
    """Record that the mounted drive just served a read."""
    global _last_read  # noqa: PLW0603 (module-level activity stamp)
    with _lock:
        _last_read = time.monotonic()


def note_write() -> None:
    """Record that the mounted drive just received a write."""
    global _last_write  # noqa: PLW0603 (module-level activity stamp)
    with _lock:
        _last_write = time.monotonic()


def enter_upload() -> None:
    """Mark a mount upload as in flight so auto-lock defers until it finishes."""
    global _active_uploads  # noqa: PLW0603 (module-level activity counter)
    with _lock:
        _active_uploads += 1


def leave_upload() -> None:
    """Mark an in-flight mount upload as finished."""
    global _active_uploads, _last_write  # noqa: PLW0603 (module-level activity state)
    with _lock:
        _active_uploads = max(0, _active_uploads - 1)
        _last_write = time.monotonic()


def active_upload_count() -> int:
    """Return the number of mounted-drive uploads currently in flight."""
    with _lock:
        return _active_uploads


def was_read_within(window: float) -> bool:
    """True if the drive served a read within the last ``window`` seconds."""
    with _lock:
        last_read = _last_read
    return last_read > 0.0 and (time.monotonic() - last_read) < window


def was_active_within(window: float) -> bool:
    """True if the drive had recent read/write I/O or an active upload."""
    now = time.monotonic()
    with _lock:
        if _active_uploads > 0:
            return True
        last = max(_last_read, _last_write)
    return last > 0.0 and (now - last) < window
