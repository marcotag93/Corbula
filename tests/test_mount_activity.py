"""Mount read-activity stamp and the auto-lock deferral signal (1.6)."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator

import pytest

from corbula.mount import activity
from corbula.mount.reader import DownloadThrottle, SequentialReader
from corbula.mount.service import _MOUNT_ACTIVE_WINDOW, MountService


def _reset_activity() -> None:
    activity._last_read = 0.0
    activity._last_write = 0.0
    activity._active_uploads = 0


def test_was_read_within_false_before_any_read() -> None:
    _reset_activity()
    assert activity.was_read_within(_MOUNT_ACTIVE_WINDOW) is False


def test_note_read_marks_recent() -> None:
    _reset_activity()
    activity.note_read()
    assert activity.was_read_within(_MOUNT_ACTIVE_WINDOW) is True


def test_stale_read_falls_outside_window() -> None:
    activity._last_read = time.monotonic() - _MOUNT_ACTIVE_WINDOW - 1
    assert activity.was_read_within(_MOUNT_ACTIVE_WINDOW) is False


class _FakeStream:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.size: int | None = len(data)

    def chunks(self, offset: int = 0) -> AsyncGenerator[bytes, None]:
        async def _gen() -> AsyncGenerator[bytes, None]:
            yield self._data[offset:]

        return _gen()


@pytest.mark.asyncio
async def test_reader_stamps_activity_on_read() -> None:
    _reset_activity()
    reader = SequentialReader(_FakeStream(b"abcdef"), DownloadThrottle())
    assert await reader.read(0, 3) == b"abc"
    assert activity.was_read_within(_MOUNT_ACTIVE_WINDOW) is True
    await reader.close()


def test_service_active_false_when_not_mounted() -> None:
    _reset_activity()
    activity.note_read()  # recent read, but nothing is mounted
    assert MountService().active() is False


def test_write_and_upload_activity_keep_mount_active() -> None:
    _reset_activity()
    assert activity.was_active_within(_MOUNT_ACTIVE_WINDOW) is False

    activity.note_write()
    assert activity.was_active_within(_MOUNT_ACTIVE_WINDOW) is True

    activity._last_write = time.monotonic() - _MOUNT_ACTIVE_WINDOW - 1
    assert activity.was_active_within(_MOUNT_ACTIVE_WINDOW) is False

    activity.enter_upload()
    assert activity.was_active_within(_MOUNT_ACTIVE_WINDOW) is True
    activity.leave_upload()
    assert activity._active_uploads == 0
    assert activity.was_active_within(_MOUNT_ACTIVE_WINDOW) is True
