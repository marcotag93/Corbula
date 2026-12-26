"""Integration tests for the /api/v1/settings endpoints."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.api.dependencies import (
    get_health_service,
    get_settings_service,
    get_storage_service,
)
from corbula.api.v1 import settings as settings_router
from corbula.db.models import Base
from corbula.db.session import Database
from corbula.services.health_service import (
    DatabaseHealth,
    FfmpegHealth,
    FloodGateHealth,
    LogHealth,
    MountHealth,
    PlayersHealth,
    SystemHealthView,
    ThumbnailCacheHealth,
)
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


class _FakeHealth:
    async def collect(self) -> SystemHealthView:
        return SystemHealthView(
            version="1.0.0",
            python_version="3.11.9",
            platform="win32",
            cryptg_available=True,
            ffmpeg=FfmpegHealth(True, True, True, "7.1"),
            players=PlayersHealth(
                preferred="mpv",
                available={"vlc": True, "frame": False, "mpv": True, "iina": False},
                detected=["VLC", "mpv"],
            ),
            mount=MountHealth(
                available=True,
                backend="WinFsp",
                mounted=False,
                mountpoint=None,
                default_mountpoint="T:",
                auto_mount=True,
                hint=None,
            ),
            flood_gate=FloodGateHealth(active=False, wait_seconds=0.0),
            thumbnail_cache=ThumbnailCacheHealth(files=5, bytes=2048, max_bytes=10240),
            logs=LogHealth(
                path="/tmp/app.log",
                exists=True,
                bytes=512,
                total_bytes=1024,
                files=2,
                level="INFO",
            ),
            database=DatabaseHealth(bytes=4096),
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
    app.dependency_overrides[get_health_service] = _FakeHealth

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


def test_downloads_path_get_set_reset_and_oserror(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = client.get("/api/v1/settings/downloads-path")
    assert default.status_code == 200
    assert default.json()["is_custom"] is False

    custom = tmp_path / "dl"
    updated = client.put("/api/v1/settings/downloads-path", json={"path": str(custom)})
    assert updated.status_code == 200
    assert updated.json()["is_custom"] is True
    assert Path(updated.json()["path"]) == custom

    cleared = client.put("/api/v1/settings/downloads-path", json={"path": None})
    assert cleared.status_code == 200
    assert cleared.json()["is_custom"] is False

    async def _raise_oserror(_self: SettingsService, _path: str | None) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(SettingsService, "set_downloads_path", _raise_oserror)
    bad = client.put("/api/v1/settings/downloads-path", json={"path": str(custom)})
    assert bad.status_code == 400


def test_auth_persistence_endpoints(client: TestClient) -> None:
    r = client.get("/api/v1/settings/auth-persistence")
    assert r.status_code == 200
    assert r.json() == {"days": 30, "last_login_iso": None}

    r = client.put("/api/v1/settings/auth-persistence", json={"days": 14})
    assert r.status_code == 200
    assert r.json()["days"] == 14

    assert client.put("/api/v1/settings/auth-persistence", json={"days": 400}).status_code == 422


def test_hidden_channels_order_and_colors_endpoints(client: TestClient) -> None:
    assert client.get("/api/v1/settings/hidden-channels").json() == {"chat_ids": []}
    assert client.post("/api/v1/settings/hidden-channels", json={"chat_id": 10}).json() == {
        "chat_ids": [10]
    }
    assert client.post("/api/v1/settings/hidden-channels", json={"chat_id": 5}).json() == {
        "chat_ids": [5, 10]
    }
    assert client.delete("/api/v1/settings/hidden-channels/5").json() == {"chat_ids": [10]}
    assert client.delete("/api/v1/settings/hidden-channels").json() == {"chat_ids": []}

    assert client.get("/api/v1/settings/channel-order").json() == {"chat_ids": []}
    assert client.put("/api/v1/settings/channel-order", json={"chat_ids": [3, 1, 2]}).json() == {
        "chat_ids": [3, 1, 2]
    }

    assert client.get("/api/v1/settings/channel-colors").json() == {"colors": {}}
    assert client.put(
        "/api/v1/settings/channel-colors", json={"chat_id": 7, "color": "#41D3DA"}
    ).json() == {"colors": {"7": "#41d3da"}}
    assert client.put(
        "/api/v1/settings/channel-colors", json={"chat_id": 7, "color": None}
    ).json() == {"colors": {}}
    assert (
        client.put(
            "/api/v1/settings/channel-colors", json={"chat_id": 7, "color": "not-hex"}
        ).status_code
        == 422
    )
    assert client.get("/api/v1/settings/theme").status_code == 404


def test_preferred_player_endpoints(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    avail = {"vlc": True, "frame": False, "mpv": True, "iina": False}
    monkeypatch.setattr(settings_router, "available_players", lambda: avail)

    r = client.get("/api/v1/settings/preferred-player")
    assert r.status_code == 200
    assert r.json() == {"player": "builtin", "available": avail}

    updated = client.put("/api/v1/settings/preferred-player", json={"player": "mpv"})
    assert updated.status_code == 200
    assert updated.json() == {"player": "mpv", "available": avail}

    assert client.get("/api/v1/settings/preferred-player").json()["player"] == "mpv"
    assert (
        client.put("/api/v1/settings/preferred-player", json={"player": "iina"}).status_code == 200
    )
    assert (
        client.put("/api/v1/settings/preferred-player", json={"player": "mplayer"}).status_code
        == 422
    )


def test_auto_mount_and_system_health_endpoints(client: TestClient) -> None:
    assert client.get("/api/v1/settings/auto-mount").json() == {"enabled": False}
    assert client.put("/api/v1/settings/auto-mount", json={"enabled": True}).json() == {
        "enabled": True
    }
    assert client.get("/api/v1/settings/auto-mount").json() == {"enabled": True}
    assert client.put("/api/v1/settings/auto-mount", json={"enabled": False}).json() == {
        "enabled": False
    }

    health = client.get("/api/v1/settings/system-health")
    assert health.status_code == 200
    body = health.json()
    assert body["cryptg_available"] is True
    assert body["ffmpeg"]["version"] == "7.1"
    assert body["players"]["detected"] == ["VLC", "mpv"]
    assert body["mount"]["backend"] == "WinFsp"
    assert body["mount"]["auto_mount"] is True
    assert body["flood_gate"] == {"active": False, "wait_seconds": 0.0}
    assert body["thumbnail_cache"] == {"files": 5, "bytes": 2048, "max_bytes": 10240}
    assert body["logs"]["files"] == 2
    assert body["database"]["bytes"] == 4096


def test_settings_service_value_errors_map_to_400(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _bad(*_args: object, **_kwargs: object) -> object:
        raise ValueError("bad value")

    monkeypatch.setattr(SettingsService, "set_auth_persistence_days", _bad)
    monkeypatch.setattr(SettingsService, "set_storage_limit", _bad)
    monkeypatch.setattr(SettingsService, "set_channel_color", _bad)
    monkeypatch.setattr(SettingsService, "set_preferred_player", _bad)

    assert client.put("/api/v1/settings/auth-persistence", json={"days": 10}).status_code == 400
    assert client.put("/api/v1/settings/storage-limit", json={"limit_bytes": 10}).status_code == 400
    assert (
        client.put(
            "/api/v1/settings/channel-colors", json={"chat_id": 1, "color": "#ffffff"}
        ).status_code
        == 400
    )
    assert (
        client.put("/api/v1/settings/preferred-player", json={"player": "vlc"}).status_code == 400
    )
