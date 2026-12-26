"""Shared pytest fixtures."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.db.models import Base
from corbula.db.session import Database


def pytest_configure() -> None:
    # Prevent Python 3.11's get_event_loop() inside pytest-asyncio from silently
    # allocating an unclosed default ProactorEventLoop on the main thread.
    asyncio.set_event_loop(None)


@pytest.fixture(autouse=True)
def _block_os_app_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tests from spawning host GUI apps (Photos, Explorer, VLC, Frame)."""
    from corbula.api.v1 import media
    from corbula.services import (
        download_service,
        external_player_service,
        update_service,
        vlc_service,
    )

    def _forbid(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Tests must mock host OS app/file launches")

    monkeypatch.setattr(download_service, "_open_with_default_app", _forbid)
    monkeypatch.setattr(download_service, "_open_in_file_manager", _forbid)
    monkeypatch.setattr(external_player_service, "launch_player", _forbid)
    monkeypatch.setattr(external_player_service, "launch_vlc", _forbid)
    monkeypatch.setattr(vlc_service, "launch_vlc", _forbid)
    monkeypatch.setattr(media, "launch_player", _forbid)
    monkeypatch.setattr(update_service, "_open_release_in_browser", _forbid)
    monkeypatch.setattr(update_service, "_spawn_update_process", _forbid)


class _InMemoryDatabase(Database):
    def __init__(self, url: str) -> None:
        self._engine = create_async_engine(
            url,
            future=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


@pytest.fixture
def tmp_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CORBULA_HOST", "127.0.0.1")
    monkeypatch.setenv("CORBULA_PORT", "8765")
    from corbula import config as cfg

    cfg.get_settings.cache_clear()
    return tmp_path


@pytest_asyncio.fixture
async def db() -> AsyncIterator[Database]:
    database = _InMemoryDatabase("sqlite+aiosqlite:///:memory:")
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield database
    finally:
        await database.dispose()
