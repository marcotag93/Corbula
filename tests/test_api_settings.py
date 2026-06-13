"""Integration tests for the storage-limit / storage-usage settings endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.api.dependencies import get_settings_service, get_storage_service
from corbula.api.v1 import settings as settings_router
from corbula.db.models import Base
from corbula.db.session import Database
from corbula.services.settings_service import SettingsService
from corbula.services.storage_service import StorageUsageView


class _MemDatabase(Database):
    def __init__(self, url: str) -> None:
        self._engine = create_async_engine(
            url,
            future=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


class _FakeStorage:
    async def usage(self) -> StorageUsageView:
        return StorageUsageView(
            used_bytes=42,
            limit_bytes=100,
            free_bytes=58,
            low=True,
            over=False,
        )


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    from corbula import config as cfg

    cfg.get_settings.cache_clear()

    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/v1")

    db = _MemDatabase("sqlite+aiosqlite:///:memory:")

    async def _setup() -> None:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_setup())
    finally:
        loop.close()

    app.dependency_overrides[get_settings_service] = lambda: SettingsService(db=db)
    app.dependency_overrides[get_storage_service] = _FakeStorage

    with TestClient(app) as c:
        yield c

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(db.dispose())
    finally:
        loop.close()


def test_storage_limit_get_default_and_update(client: TestClient) -> None:
    r = client.get("/api/v1/settings/storage-limit")
    assert r.status_code == 200
    assert r.json()["limit_bytes"] == 50 * 1024**3

    new_limit = 8 * 1024**3
    r = client.put("/api/v1/settings/storage-limit", json={"limit_bytes": new_limit})
    assert r.status_code == 200
    assert r.json()["limit_bytes"] == new_limit

    r = client.get("/api/v1/settings/storage-limit")
    assert r.json()["limit_bytes"] == new_limit


def test_storage_limit_rejects_negative(client: TestClient) -> None:
    r = client.put("/api/v1/settings/storage-limit", json={"limit_bytes": -1})
    assert r.status_code == 422  # schema Field(ge=0)


def test_storage_usage_endpoint(client: TestClient) -> None:
    r = client.get("/api/v1/settings/storage-usage")
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "used_bytes": 42,
        "limit_bytes": 100,
        "free_bytes": 58,
        "low": True,
        "over": False,
    }
