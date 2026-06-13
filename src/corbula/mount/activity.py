"""Last-read activity stamp for the mounted drive.

The GUI auto-lock unmounts the drive (so a locked session leaves nothing readable
in Explorer) and re-mounts on unlock. To avoid yanking the drive out from under an
actively-watched file, a mount read stamps the time here and the auto-lock timer
treats recent drive I/O as activity.
"""

from __future__ import annotations

import time

_last_read: float = 0.0


def note_read() -> None:
    """Record that the mounted drive just served a read."""
    global _last_read  # noqa: PLW0603 (module-level activity stamp)
    _last_read = time.monotonic()


def was_read_within(window: float) -> bool:
    """True if the drive served a read within the last ``window`` seconds."""
    return _last_read > 0.0 and (time.monotonic() - _last_read) < window
