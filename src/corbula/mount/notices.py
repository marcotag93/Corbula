"""User-facing notices raised from WinFsp callbacks, drained by the GUI.

A mount write callback runs on a WinFsp worker thread and can only signal failure
to Explorer through a fixed NTSTATUS (e.g. ACCESS_DENIED) — there is no way to put
a custom message in the OS copy dialog. So when a copy is refused for an
actionable reason (the destination folder has no bound upload channel) we record a
short message here; the GUI polls and surfaces it as a toast. Access is locked
because producers are WinFsp threads and the consumer is the HTTP layer.
"""

from __future__ import annotations

import threading
from collections import deque

_MAX = 50
_lock = threading.Lock()
_notices: deque[str] = deque(maxlen=_MAX)


def record_notice(message: str) -> None:
    with _lock:
        if message not in _notices:  # collapse Explorer's retries of the same op
            _notices.append(message)


def drain_notices() -> list[str]:
    with _lock:
        out = list(_notices)
        _notices.clear()
        return out
