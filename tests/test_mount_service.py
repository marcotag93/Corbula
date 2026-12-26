"""Tests for MountService & MountManager bring-up, teardown, locking, and timeout guards."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from corbula.mount import activity as mount_activity
from corbula.mount import notices as mount_notices
from corbula.mount import service as service_mod
from corbula.mount.manager import MountManager
from corbula.mount.service import (
    MountLoopUnavailableError,
    MountNotAvailableError,
    MountService,
    MountStartTimeoutError,
)

_IS_WINDOWS = sys.platform == "win32"
_VALID_TARGET = "W:" if _IS_WINDOWS else str(Path("/tmp/corbula-test-mount").resolve(strict=False))
_RAW_TARGET = "w:\\" if _IS_WINDOWS else "  /tmp/corbula-test-mount  "


class _FakeSettings:
    def __init__(self, drive: str = _VALID_TARGET) -> None:
        self._drive = drive
        self.saved: str | None = None

    async def get_mount_drive(self) -> str:
        return self._drive

    async def set_mount_drive(self, value: str) -> str:
        self.saved = value
        return value


class _FakeManager:
    def __init__(
        self,
        *,
        hang: bool = False,
        mountpoint: str = _VALID_TARGET,
        gate: threading.Event | None = None,
        started: threading.Event | None = None,
        fail: Exception | None = None,
    ) -> None:
        self._hang = hang
        self._gate = gate
        self._started = started
        self._fail = fail
        self._mounted = False
        self.mountpoint = mountpoint
        self.unmount_called = False

    def mount(self) -> None:
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            self._gate.wait(timeout=5.0)
        if self._hang:
            time.sleep(0.5)
        if self._fail is not None:
            raise self._fail
        self._mounted = True

    def unmount(self) -> None:
        self.unmount_called = True
        self._mounted = False
        if self._gate is not None:
            self._gate.set()

    @property
    def is_mounted(self) -> bool:
        return self._mounted


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, manager: _FakeManager) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", lambda **kwargs: manager)


async def test_mount_requires_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: False)
    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    with pytest.raises(MountNotAvailableError):
        await service.mount(_VALID_TARGET)


async def test_mount_requires_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", lambda: None)
    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    with pytest.raises(MountLoopUnavailableError):
        await service.mount(_VALID_TARGET)


async def test_mount_success_normalizes_and_persists_drive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_mountpoints: list[str] = []

    def _make_manager(**kwargs: Any) -> _FakeManager:
        seen_mountpoints.append(str(kwargs["mountpoint"]))
        return _FakeManager(mountpoint=str(kwargs["mountpoint"]))

    settings = _FakeSettings()
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", _make_manager)
    service = MountService(settings=settings)  # type: ignore[arg-type]

    status = await service.mount(_RAW_TARGET)

    assert status.mounted is True
    assert status.mountpoint == _VALID_TARGET
    assert seen_mountpoints == [_VALID_TARGET]
    assert settings.saved == _VALID_TARGET
    assert await service.default_mountpoint() == _VALID_TARGET


async def test_mount_rejects_invalid_target_and_does_not_persist_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = 0

    def _make_failing(**kwargs: Any) -> _FakeManager:
        nonlocal created
        created += 1
        return _FakeManager(mountpoint=str(kwargs["mountpoint"]), fail=OSError("drive busy"))

    settings = _FakeSettings()
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", _make_failing)
    service = MountService(settings=settings)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        await service.mount("relative/not-valid")
    assert created == 0
    assert settings.saved is None

    with pytest.raises(OSError, match="drive busy"):
        await service.mount(_VALID_TARGET)
    assert created == 1
    assert settings.saved is None
    assert service.status().mounted is False


async def test_mount_timeout_tears_down(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager(hang=True)
    settings = _FakeSettings()
    _patch_runtime(monkeypatch, manager)
    monkeypatch.setattr(service_mod, "_MOUNT_START_TIMEOUT", 0.05)
    service = MountService(settings=settings)  # type: ignore[arg-type]

    with pytest.raises(MountStartTimeoutError):
        await service.mount(_VALID_TARGET)

    assert manager.unmount_called is True
    assert settings.saved is None
    assert service.status().mounted is False


async def test_real_mount_manager_stops_blocking_backend_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BlockingBackend:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.stop_calls = 0

        def start(self) -> None:
            self.started.set()
            self.release.wait(timeout=5.0)

        def stop(self) -> None:
            self.stop_calls += 1
            self.release.set()

    backend = _BlockingBackend()
    created_managers: list[MountManager] = []

    def _build_real_manager(**kwargs: Any) -> MountManager:
        mgr = MountManager(**kwargs)
        monkeypatch.setattr(mgr, "_create_backend", lambda: backend)
        created_managers.append(mgr)
        return mgr

    settings = _FakeSettings()
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", _build_real_manager)
    monkeypatch.setattr(service_mod, "_MOUNT_START_TIMEOUT", 0.05)

    service = MountService(settings=settings)  # type: ignore[arg-type]
    with pytest.raises(MountStartTimeoutError):
        await service.mount(_VALID_TARGET)

    assert backend.started.is_set()
    assert backend.stop_calls >= 1
    assert created_managers[0].is_mounted is False
    assert settings.saved is None
    assert service.status().mounted is False


async def test_mount_manager_stops_backend_if_start_finishes_after_abort() -> None:
    started = threading.Event()
    finish_start = threading.Event()
    stop_calls = 0

    class _LateBackend:
        def start(self) -> None:
            started.set()
            finish_start.wait(timeout=5.0)

        def stop(self) -> None:
            nonlocal stop_calls
            stop_calls += 1

    mgr = MountManager(mountpoint=_VALID_TARGET, loop=asyncio.get_running_loop())
    mgr._create_backend = _LateBackend  # type: ignore[method-assign]

    mount_thread = threading.Thread(target=mgr.mount)
    mount_thread.start()
    assert started.wait(timeout=2.0)

    # Unmount runs while start() is still blocked (stop does not unblock start here).
    mgr.unmount()
    assert stop_calls == 1
    assert mgr.is_mounted is False

    # When start() finishes late, MountManager stops it again and stays unmounted.
    finish_start.set()
    mount_thread.join(timeout=2.0)
    assert not mount_thread.is_alive()
    assert stop_calls == 2
    assert mgr.is_mounted is False


async def test_concurrent_mount_calls_serialize_and_mount_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    gate = threading.Event()
    managers: list[_FakeManager] = []

    def _make_manager(**kwargs: Any) -> _FakeManager:
        mgr = _FakeManager(
            mountpoint=str(kwargs["mountpoint"]),
            started=started,
            gate=gate,
        )
        managers.append(mgr)
        return mgr

    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", _make_manager)

    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    first = asyncio.create_task(service.mount(_VALID_TARGET))
    await asyncio.to_thread(started.wait, 2.0)
    second = asyncio.create_task(service.mount(_VALID_TARGET))
    await asyncio.sleep(0.02)
    gate.set()

    s1, s2 = await asyncio.gather(first, second)
    assert len(managers) == 1
    assert s1.mounted is True
    assert s2.mounted is True


async def test_concurrent_unmount_waits_for_inflight_mount_and_clears_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    gate = threading.Event()
    manager = _FakeManager(started=started, gate=gate)
    _patch_runtime(monkeypatch, manager)

    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    mount_task = asyncio.create_task(service.mount(_VALID_TARGET))
    await asyncio.to_thread(started.wait, 2.0)

    unmount_task = asyncio.create_task(service.unmount())
    await asyncio.sleep(0.02)
    assert not unmount_task.done()

    gate.set()
    await mount_task
    status = await unmount_task

    assert manager.unmount_called is True
    assert status.mounted is False
    assert service._manager is None


async def test_mount_cancellation_unmounts_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    started = threading.Event()
    gate = threading.Event()
    manager = _FakeManager(started=started, gate=gate)
    settings = _FakeSettings()
    _patch_runtime(monkeypatch, manager)

    service = MountService(settings=settings)  # type: ignore[arg-type]
    task = asyncio.create_task(service.mount(_VALID_TARGET))
    await asyncio.to_thread(started.wait, 2.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.unmount_called is True
    assert service._manager is None
    assert settings.saved is None


async def test_unmount_delegates_to_manager_and_clears_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _FakeManager()
    manager._mounted = True
    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    service._manager = manager  # type: ignore[assignment]

    status = await service.unmount()

    assert manager.unmount_called is True
    assert status.mounted is False
    assert service._manager is None


def test_mount_service_active_and_notices(monkeypatch: pytest.MonkeyPatch) -> None:
    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    assert service.active() is False

    manager = _FakeManager()
    manager._mounted = True
    service._manager = manager  # type: ignore[assignment]
    mount_activity.note_read()
    assert service.active() is True

    mount_notices.drain_notices()
    mount_notices.record_notice("test notice")
    assert service.notices() == ["test notice"]
    assert service.notices() == []


async def test_mount_manager_reflects_backend_is_alive_and_closes_handles_on_unmount() -> None:
    closed_handles = 0

    class _Ops:
        def close_all(self) -> None:
            nonlocal closed_handles
            closed_handles += 1

    class _AliveBackend:
        def __init__(self) -> None:
            self.alive = True
            self._operations = _Ops()

        @property
        def is_alive(self) -> bool:
            return self.alive

        def start(self) -> None:
            pass

        def stop(self) -> None:
            self.alive = False

    backend = _AliveBackend()
    mgr = MountManager(mountpoint=_VALID_TARGET, loop=asyncio.get_running_loop())
    mgr._create_backend = lambda: backend  # type: ignore[method-assign]

    mgr.mount()
    assert mgr.is_mounted is True
    backend.alive = False
    assert mgr.is_mounted is False

    mgr.unmount()
    assert closed_handles == 1
    assert mgr.is_mounted is False


async def test_mount_cleans_up_dead_manager_before_remounting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dead = _FakeManager(mountpoint=_VALID_TARGET)
    dead._mounted = False
    fresh = _FakeManager(mountpoint=_VALID_TARGET)

    _patch_runtime(monkeypatch, fresh)
    service = MountService(settings=_FakeSettings())  # type: ignore[arg-type]
    service._manager = dead  # type: ignore[assignment]

    status = await service.mount(_VALID_TARGET)

    assert dead.unmount_called is True
    assert status.mounted is True
    assert service._manager is fresh


async def test_mount_service_passes_shared_dependencies_to_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture_manager(**kwargs: Any) -> _FakeManager:
        captured.update(kwargs)
        return _FakeManager(mountpoint=str(kwargs["mountpoint"]))

    shared_folders = object()
    shared_reader = object()
    shared_storage = object()
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_running_loop)
    monkeypatch.setattr(service_mod, "MountManager", _capture_manager)

    service = MountService(
        settings=_FakeSettings(),  # type: ignore[arg-type]
        folders=shared_folders,  # type: ignore[arg-type]
        reader=shared_reader,  # type: ignore[arg-type]
        storage=shared_storage,  # type: ignore[arg-type]
    )
    await service.mount(_VALID_TARGET)

    assert captured["folders"] is shared_folders
    assert captured["reader"] is shared_reader
    assert captured["storage"] is shared_storage


async def test_unmount_cancels_active_mount_uploads_before_stopping_manager() -> None:
    events: list[str] = []

    class _Uploader:
        def __init__(self, fail: bool = False) -> None:
            self._fail = fail

        async def cancel_mount_uploads(self) -> int:
            events.append("cancel_mount_uploads")
            if self._fail:
                raise RuntimeError("boom")
            return 1

    class _OrderedManager(_FakeManager):
        def unmount(self) -> None:
            events.append("manager.unmount")
            super().unmount()

    manager = _OrderedManager()
    manager._mounted = True
    service = MountService(
        settings=_FakeSettings(),  # type: ignore[arg-type]
        uploader=_Uploader(),  # type: ignore[arg-type]
    )
    service._manager = manager  # type: ignore[assignment]
    await service.unmount()
    assert events == ["cancel_mount_uploads", "manager.unmount"]

    # An upload cancellation failure must never prevent unmounting the driver.
    events.clear()
    manager2 = _OrderedManager()
    manager2._mounted = True
    service2 = MountService(
        settings=_FakeSettings(),  # type: ignore[arg-type]
        uploader=_Uploader(fail=True),  # type: ignore[arg-type]
    )
    service2._manager = manager2  # type: ignore[assignment]
    await service2.unmount()
    assert events == ["cancel_mount_uploads", "manager.unmount"]
    assert manager2.unmount_called is True
