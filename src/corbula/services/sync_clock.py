"""Hybrid logical clock (HLC) for cross-machine structure sync.

An HLC stamps every structure mutation with a value that is **totally ordered
across machines**, so merges can resolve conflicts last-writer-wins without a
central server. Each stamp is a fixed-width, lexicographically-sortable string::

    "{wall_ms:013d}.{counter:06d}.{device_id}"

The numeric prefix tracks wall-clock milliseconds (advanced monotonically so a
laggy clock never goes backwards), the counter disambiguates events within the
same millisecond, and the device id is the final tiebreak guaranteeing a total
order between machines. Plain string ``<`` compares two stamps correctly.

Pure and stateless — the caller persists the latest stamp (see
``SyncService``); nothing here touches the DB or the wall clock except through
the ``now_ms`` argument, which keeps it deterministically testable.
"""

from __future__ import annotations

import re
from typing import NamedTuple

_WALL_WIDTH = 13
_COUNTER_WIDTH = 6
_MAX_WALL_MS = 10**_WALL_WIDTH - 1
_MAX_COUNTER = 10**_COUNTER_WIDTH - 1
_MAX_FUTURE_DRIFT_MS = 300_000
HLC_RE = re.compile(r"^\d{13}\.\d{6}\.[a-zA-Z0-9_-]{1,19}$")
_DEVICE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,19}$")


class _Parts(NamedTuple):
    wall_ms: int
    counter: int
    device_id: str


def is_valid_hlc(stamp: object) -> bool:
    return isinstance(stamp, str) and bool(HLC_RE.fullmatch(stamp))


def _normalize(wall_ms: int, counter: int) -> tuple[int, int]:
    wall_ms = max(0, wall_ms)
    counter = max(0, counter)
    if counter > _MAX_COUNTER:
        carry, counter = divmod(counter, _MAX_COUNTER + 1)
        wall_ms += carry
    if wall_ms > _MAX_WALL_MS:
        raise ValueError("HLC wall_ms overflow")
    return wall_ms, counter


def format_hlc(wall_ms: int, counter: int, device_id: str) -> str:
    if not _DEVICE_ID_RE.fullmatch(device_id):
        raise ValueError(f"Invalid HLC device_id: {device_id!r}")
    norm_wall, norm_counter = _normalize(wall_ms, counter)
    return f"{norm_wall:0{_WALL_WIDTH}d}.{norm_counter:0{_COUNTER_WIDTH}d}.{device_id}"


def parse_hlc(stamp: str) -> _Parts:
    if not is_valid_hlc(stamp):
        raise ValueError(f"Invalid HLC stamp: {stamp!r}")
    wall_str, counter_str, device_id = stamp.split(".", 2)
    return _Parts(int(wall_str), int(counter_str), device_id)


def tick(last: str | None, now_ms: int, device_id: str) -> str:
    """Stamp a new *local* event, advancing the clock monotonically."""
    last_wall, last_counter = (0, 0)
    if last:
        parts = parse_hlc(last)
        last_wall, last_counter = parts.wall_ms, parts.counter
    if now_ms > last_wall:
        return format_hlc(now_ms, 0, device_id)
    return format_hlc(last_wall, last_counter + 1, device_id)


def merge(last: str | None, remote: str, now_ms: int, device_id: str) -> str:
    """Stamp the *receipt* of a remote event, folding its clock into ours so
    subsequent local events sort strictly after everything seen so far."""
    last_wall, last_counter = (0, 0)
    if last:
        parts = parse_hlc(last)
        last_wall, last_counter = parts.wall_ms, parts.counter
    remote_parts = parse_hlc(remote)
    remote_wall, remote_counter = remote_parts.wall_ms, remote_parts.counter
    max_wall = now_ms + _MAX_FUTURE_DRIFT_MS
    if remote_wall > max_wall:
        remote_wall = max_wall
        remote_counter = 0

    wall = max(now_ms, last_wall, remote_wall)
    if wall == last_wall and wall == remote_wall:
        counter = max(last_counter, remote_counter) + 1
    elif wall == last_wall:
        counter = last_counter + 1
    elif wall == remote_wall:
        counter = remote_counter + 1
    else:
        counter = 0
    return format_hlc(wall, counter, device_id)
