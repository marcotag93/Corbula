"""Tests for MountService bring-up, teardown, and the start-timeout guard."""

from __future__ import annotations

import asyncio
import time

import pytest

from corbula.mount import service as service_mod
from corbula.mount.service import (
    MountLoopUnavailableError,
    MountNotAvailableError,
    MountService,
    MountStartTimeoutError,
)


class _FakeSettings:
    def __init__(self, drive: str = "W:") -> None:
        self._drive = drive
        self.saved: str | None = None

    async def get_mount_drive(self) -> str:
        return self._drive

    async def set_mount_drive(self, value: str) -> None:
        self.saved = value


class _FakeManager:
    def __init__(self, *, hang: bool = False, mountpoint: str = "W:") -> None:
        self._hang = hang
        self._mounted = False
        self.mountpoint = mountpoint
        self.unmount_called = False

    def mount(self) -> None:
        if self._hang:
            time.sleep(0.5)
        self._mounted = True

    def unmount(self) -> None:
        self.unmount_called = True
        self._mounted = False

    @property
    def is_mounted(self) -> bool:
        return self._mounted


def _patch_runtime(monkeypatch: pytest.MonkeyPatch, manager: _FakeManager) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", asyncio.get_event_loop)
    monkeypatch.setattr(service_mod, "MountManager", lambda **kwargs: manager)


async def test_mount_requires_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: False)
    service = MountService(settings=_FakeSettings())
    with pytest.raises(MountNotAvailableError):
        await service.mount("W:")


async def test_mount_requires_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "backend_available", lambda: True)
    monkeypatch.setattr(service_mod, "get_app_loop", lambda: None)
    service = MountService(settings=_FakeSettings())
    with pytest.raises(MountLoopUnavailableError):
        await service.mount("W:")


async def test_mount_success_persists_drive(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    settings = _FakeSettings()
    _patch_runtime(monkeypatch, manager)
    service = MountService(settings=settings)

    status = await service.mount("W:")

    assert status.mounted is True
    assert status.mountpoint == "W:"
    assert settings.saved == "W:"


async def test_mount_timeout_tears_down(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager(hang=True)
    _patch_runtime(monkeypatch, manager)
    monkeypatch.setattr(service_mod, "_MOUNT_START_TIMEOUT", 0.05)
    service = MountService(settings=_FakeSettings())

    with pytest.raises(MountStartTimeoutError):
        await service.mount("W:")

    assert manager.unmount_called is True
    assert service.status().mounted is False


async def test_unmount_delegates_to_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _FakeManager()
    manager._mounted = True
    service = MountService(settings=_FakeSettings())
    service._manager = manager

    status = await service.unmount()

    assert manager.unmount_called is True
    assert status.mounted is False
