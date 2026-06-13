"""Process-wide library revision token.

Incremented on every local mutation of the virtual-folder tree (from the GUI or
the WinFsp mount — both funnel through :class:`FolderService`). Clients poll a
cheap revision endpoint and skip the full folder/items fetch when the token is
unchanged. In-memory only: it tracks changes within a running session, which is
all the mount auto-refresh needs.
"""

from __future__ import annotations

# Single-element holder so bump() mutates module state without a `global`.
_revision = [0]


def bump() -> int:
    """Advance the revision after a tree mutation; returns the new value."""
    _revision[0] += 1
    return _revision[0]


def current() -> int:
    """The current revision token."""
    return _revision[0]
