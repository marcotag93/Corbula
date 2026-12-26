"""VLC media player launcher aliases.

Preserved for backward compatibility; all discovery and launch logic lives in
:mod:`corbula.services.external_player_service`.
"""

from __future__ import annotations

from .external_player_service import (
    _VLC_MAC_PATHS,
    _VLC_WIN_PATHS,
    _find_on_path,
    _validate_stream_url,
    launch_vlc,
    vlc_available,
)

__all__ = [
    "_VLC_MAC_PATHS",
    "_VLC_WIN_PATHS",
    "_find_on_path",
    "_validate_stream_url",
    "launch_vlc",
    "vlc_available",
]
