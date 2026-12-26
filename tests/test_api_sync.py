"""HTTP tests for /api/v1/sync endpoints with a fake SyncService."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import BinaryIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.api.dependencies import get_settings_service, get_sync_service
from corbula.api.v1 import sync as sync_router
from corbula.db.models import Base
from corbula.db.session import Database
from corbula.services.settings_service import SettingsService
from corbula.services.sync_crypto import SyncDecryptionError
from corbula.services.sync_service import (
    DEFAULT_SEGMENT_WARN_THRESHOLD,
    PrunePlan,
    PruneSegment,
    PullResult,
    PushResult,
    SegmentCount,
    SyncEncryptionKeyMissingError,
    SyncService,
    SyncStatus,
)
from corbula.telegram.client import FloodWaitError
from corbula.telegram.readers import (
    SYNC_CHANNEL_TITLE,
    ChatNotAllowedError,
    DialogInfo,
    SyncSegment,
)
from corbula.telegram.uploader import SyncChannelCreateError

_UNSET = object()


class _FakeSettingsService:
    def __init__(self) -> None:
        self.hidden_channels: list[int] = []

    async def get_hidden_channels(self) -> list[int]:
        return list(self.hidden_channels)


class _FakeSyncService:
    def __init__(self) -> None:
        self._status = SyncStatus(
            enabled=False,
            device_id="dev-1",
            device_name="Workstation",
            epoch=1,
            high_watermark=10,
            pending_ops=2,
            last_synced_at="2026-01-01T00:00:00+00:00",
            chat_id=None,
            warn_threshold=DEFAULT_SEGMENT_WARN_THRESHOLD,
        )
        self.needs_snapshot = False
        self.snapshot_pushes = 0
        self.calls: list[str] = []
        self.fail_snapshot = False
        self.fail_count = False
        self.fail_pull = False
        self.fail_pull_decrypt = False
        self.fail_push = False
        self.reject_chat = False
        self.fail_create_channel: Exception | None = None
        self.fail_settings: Exception | None = None
        self.fail_configure_encryption: Exception | None = None
        self.fail_reset: Exception | None = None
        self.fail_reset_key = False
        self.fail_prune: Exception | None = None
        self.cancelled_scheduled = 0
        self.cancel_clear_errors: list[bool] = []
        self.scheduled_delays: list[float] = []
        self.auto_channel_id = -100777
        self.auto_channel_created = True
        self.auto_channel_hide_calls: list[bool] = []
        self.settings_kwargs: list[dict[str, object]] = []
        self.configure_calls: list[tuple[str, bool]] = []
        self.settings_service: _FakeSettingsService | None = None

    async def cancel_scheduled(self, *, clear_error: bool = True) -> None:
        self.calls.append("cancel_scheduled")
        self.cancelled_scheduled += 1
        self.cancel_clear_errors.append(clear_error)
        if clear_error:
            self._status = replace(self._status, last_error=None)

    def schedule_push(self, delay: float = 2.5) -> None:
        self.calls.append("schedule_push")
        self.scheduled_delays.append(delay)

    async def status(self) -> SyncStatus:
        return self._status

    async def ensure_sync_channel(self, *, hide_by_default: bool = True) -> tuple[int, bool]:
        self.calls.append("ensure_sync_channel")
        self.auto_channel_hide_calls.append(hide_by_default)
        if self.fail_create_channel is not None:
            raise self.fail_create_channel
        created = self.auto_channel_created
        self.auto_channel_created = False
        self._status = replace(self._status, managed_chat_id=self.auto_channel_id)
        if (
            hide_by_default
            and created
            and self.settings_service is not None
            and self.auto_channel_id not in self.settings_service.hidden_channels
        ):
            self.settings_service.hidden_channels.append(self.auto_channel_id)
        return self.auto_channel_id, created

    async def set_settings(
        self,
        *,
        enabled: bool | None = None,
        device_name: str | None = None,
        chat_id: object = _UNSET,
        warn_threshold: int | None = None,
        auto_gc: bool | None = None,
        auto_create_channel: bool = False,
    ) -> tuple[SyncStatus, bool]:
        recorded: dict[str, object] = {
            "enabled": enabled,
            "device_name": device_name,
            "warn_threshold": warn_threshold,
            "auto_gc": auto_gc,
            "auto_create_channel": auto_create_channel,
        }
        if chat_id is not _UNSET:
            recorded["chat_id"] = chat_id
        self.settings_kwargs.append(recorded)
        if self.fail_settings is not None:
            raise self.fail_settings
        if self.reject_chat and chat_id not in (_UNSET, None, 0):
            raise ChatNotAllowedError("Sync channel not allowed")
        new_enabled = self._status.enabled if enabled is None else enabled
        if auto_create_channel and new_enabled and chat_id in (_UNSET, None, 0):
            if self.fail_create_channel is not None:
                raise self.fail_create_channel
            new_chat: int | None = self.auto_channel_id
            managed_id: int | None = self.auto_channel_id
            auto_gc_supported = True
        elif chat_id is _UNSET:
            new_chat = self._status.chat_id
            managed_id = self._status.managed_chat_id
            auto_gc_supported = self._status.auto_gc_supported
        else:
            raw_chat = int(chat_id) if isinstance(chat_id, int) else 0
            new_chat = raw_chat or None
            managed_id = self._status.managed_chat_id
            auto_gc_supported = new_chat is not None
        self._status = replace(
            self._status,
            enabled=new_enabled,
            device_name=self._status.device_name if device_name is None else device_name,
            chat_id=new_chat,
            warn_threshold=(
                self._status.warn_threshold if warn_threshold is None else warn_threshold
            ),
            auto_gc_supported=auto_gc_supported,
            auto_gc_enabled=(self._status.auto_gc_enabled if auto_gc is None else auto_gc),
            managed_chat_id=managed_id,
        )
        return self._status, self.needs_snapshot

    async def push_snapshot(self) -> bool:
        self.calls.append("push_snapshot")
        self.snapshot_pushes += 1
        if self.fail_snapshot:
            raise RuntimeError("telegram offline")
        return True

    async def segment_count(self) -> SegmentCount:
        if self.fail_count:
            raise RuntimeError("network error")
        return SegmentCount(count=12, threshold=100, over=False, chat_id=None)

    async def pull(self) -> PullResult:
        self.calls.append("pull")
        if self.fail_pull_decrypt:
            self._status = replace(self._status, last_error="wrong passphrase")
            raise SyncDecryptionError("wrong passphrase")
        if self.fail_pull:
            self._status = replace(self._status, last_error="pull boom")
            raise RuntimeError("pull boom")
        self._status = replace(self._status, last_error=None)
        return PullResult(applied=3, segments=1, epoch=2, changed=True)

    async def push(self) -> PushResult:
        if self.fail_push:
            raise RuntimeError("push boom")
        return PushResult(pushed_ops=4, segment_uploaded=True)

    async def configure_encryption(
        self, passphrase: str, *, push_snapshot: bool = True
    ) -> SyncStatus:
        self.calls.append("configure_encryption")
        self.configure_calls.append((passphrase, push_snapshot))
        if len(passphrase.strip()) < 8:
            raise ValueError("Sync passphrase must be at least 8 characters")
        if self.fail_configure_encryption is not None:
            self._status = replace(self._status, last_error=str(self.fail_configure_encryption))
            raise self.fail_configure_encryption
        self._status = replace(self._status, encrypted=True, has_passphrase=True, last_error=None)
        return self._status

    async def disable_encryption(self) -> SyncStatus:
        self.calls.append("disable_encryption")
        self._status = replace(self._status, encrypted=False, has_passphrase=False)
        return self._status

    async def reset_epoch_and_push(self) -> int:
        self.calls.append("reset_epoch")
        if self.fail_reset is not None:
            raise self.fail_reset
        if self.fail_reset_key:
            raise SyncEncryptionKeyMissingError("missing passphrase")
        if self.reject_chat:
            raise ChatNotAllowedError("disallowed")
        self._status = replace(self._status, epoch=self._status.epoch + 1)
        return self._status.epoch

    async def prepare_prune_plan(self) -> PrunePlan:
        self.calls.append("prune_plan")
        if self.fail_prune is not None:
            raise self.fail_prune
        return PrunePlan(
            chat_id=self._status.chat_id,
            checkpoint=PruneSegment(message_id=50, file_name=".corbula-sync-e000001-cp.json"),
            prunable=[
                PruneSegment(message_id=10, file_name=".corbula-sync-e000001-a.json"),
                PruneSegment(message_id=20, file_name=".corbula-sync-e000001-b.json"),
            ],
            total_segments=3,
            prunable_count=2,
            encrypted=self._status.encrypted,
        )


@pytest.fixture
def sync_env() -> Iterator[tuple[TestClient, _FakeSyncService]]:
    svc = _FakeSyncService()
    settings_svc = _FakeSettingsService()
    svc.settings_service = settings_svc
    app = FastAPI()
    app.include_router(sync_router.router, prefix="/api/v1")
    app.dependency_overrides[get_sync_service] = lambda: svc
    app.dependency_overrides[get_settings_service] = lambda: settings_svc
    with TestClient(app) as client:
        yield client, svc


def test_sync_status_and_settings_snapshot_paths(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env

    r = client.get("/api/v1/sync/status")
    assert r.status_code == 200
    body = r.json()
    assert body["device_id"] == "dev-1"
    assert body["auto_gc_supported"] is False
    assert body["auto_gc_enabled"] is True
    assert body["managed_chat_id"] is None

    r = client.put("/api/v1/sync/settings", json={"enabled": True, "device_name": "Laptop"})
    assert r.status_code == 200
    assert r.json()["enabled"] is True
    assert svc.snapshot_pushes == 0

    svc.needs_snapshot = True
    svc.calls.clear()
    r = client.put(
        "/api/v1/sync/settings",
        json={"chat_id": -100123, "warn_threshold": 50, "auto_gc": False},
    )
    assert r.status_code == 200
    assert r.json()["chat_id"] == -100123
    assert r.json()["auto_gc_supported"] is True
    assert r.json()["auto_gc_enabled"] is False
    assert svc.snapshot_pushes == 1
    assert svc.calls == ["pull", "push_snapshot"]

    # Partial update omitting chat_id preserves existing chat_id.
    svc.needs_snapshot = False
    r = client.put("/api/v1/sync/settings", json={"warn_threshold": 40})
    assert r.status_code == 200
    assert r.json()["chat_id"] == -100123
    assert "chat_id" not in svc.settings_kwargs[-1]

    # Switch to Saved Messages (chat_id=0) disables auto_gc_supported.
    r = client.put("/api/v1/sync/settings", json={"chat_id": 0})
    assert r.status_code == 200
    assert r.json()["chat_id"] is None
    assert r.json()["auto_gc_supported"] is False


def test_sync_settings_auto_create_and_error_paths(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env

    # Auto-create channel through PUT /sync/settings.
    svc.needs_snapshot = True
    r = client.put(
        "/api/v1/sync/settings",
        json={"enabled": True, "auto_create_channel": True, "auto_gc": True},
    )
    assert r.status_code == 200
    assert r.json()["chat_id"] == -100777
    assert r.json()["managed_chat_id"] == -100777
    assert r.json()["auto_gc_supported"] is True
    assert r.json()["auto_gc_enabled"] is True
    assert svc.settings_kwargs[-1]["auto_create_channel"] is True
    assert svc.calls == ["pull", "push_snapshot"]

    # Initial pull decryption or network errors skip snapshot push, cancel any
    # scheduled background push without clearing last_error, and surface status.
    svc.calls.clear()
    svc.cancel_clear_errors.clear()
    svc.fail_pull_decrypt = True
    r = client.put("/api/v1/sync/settings", json={"enabled": True})
    assert r.status_code == 200
    assert svc.calls == ["pull", "cancel_scheduled"]
    assert svc.cancel_clear_errors == [False]
    assert r.json()["last_error"] == "wrong passphrase"
    svc.fail_pull_decrypt = False

    svc.calls.clear()
    svc.cancel_clear_errors.clear()
    svc.fail_pull = True
    r = client.put("/api/v1/sync/settings", json={"enabled": True})
    assert r.status_code == 200
    assert svc.calls == ["pull", "cancel_scheduled"]
    assert svc.cancel_clear_errors == [False]
    assert r.json()["last_error"] == "pull boom"
    svc.fail_pull = False

    # Initial snapshot push errors are best-effort and must not fail settings save.
    svc.needs_snapshot = True
    svc.fail_snapshot = True
    r = client.put("/api/v1/sync/settings", json={"enabled": True})
    assert r.status_code == 200
    assert svc.snapshot_pushes == 2
    svc.fail_snapshot = False

    svc.fail_create_channel = SyncChannelCreateError("channel limit reached")
    r = client.put(
        "/api/v1/sync/settings",
        json={"enabled": True, "auto_create_channel": True},
    )
    assert r.status_code == 409
    assert "channel limit reached" in r.json()["detail"]
    svc.fail_create_channel = None

    svc.reject_chat = True
    r = client.put("/api/v1/sync/settings", json={"chat_id": -999999})
    assert r.status_code == 403
    svc.reject_chat = False

    # Transient Telegram failure maps to 503 without leaking internal details.
    svc.fail_settings = ConnectionError("tcp timeout")
    r = client.put("/api/v1/sync/settings", json={"enabled": True, "auto_create_channel": True})
    assert r.status_code == 503
    assert "tcp timeout" not in r.json()["detail"]
    svc.fail_settings = None


def test_sync_auto_create_channel_endpoint(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env

    # First call creates and hides the managed sync channel.
    r = client.post("/api/v1/sync/channel/auto-create")
    assert r.status_code == 200
    assert r.json() == {
        "chat_id": -100777,
        "title": SYNC_CHANNEL_TITLE,
        "created": True,
        "hidden": True,
    }
    assert svc.auto_channel_hide_calls == [True]

    # Second call reuses the channel idempotently and reflects current hidden state.
    r = client.post("/api/v1/sync/channel/auto-create")
    assert r.status_code == 200
    assert r.json() == {
        "chat_id": -100777,
        "title": SYNC_CHANNEL_TITLE,
        "created": False,
        "hidden": True,
    }

    assert svc.settings_service is not None
    svc.settings_service.hidden_channels.clear()
    r = client.post("/api/v1/sync/channel/auto-create")
    assert r.status_code == 200
    assert r.json()["created"] is False
    assert r.json()["hidden"] is False

    # Channel creation errors map to 409 Conflict.
    svc.fail_create_channel = SyncChannelCreateError("Telegram account channel limit reached.")
    r = client.post("/api/v1/sync/channel/auto-create")
    assert r.status_code == 409
    assert "channel limit reached" in r.json()["detail"]

    # Transient Telegram failure maps to 503 without leaking internal details.
    svc.fail_create_channel = ConnectionError("telegram down")
    r = client.post("/api/v1/sync/channel/auto-create")
    assert r.status_code == 503
    assert "telegram down" not in r.json()["detail"]
    svc.fail_create_channel = None


def test_sync_segment_count_pull_and_push_best_effort(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env

    assert client.get("/api/v1/sync/segment-count").json() == {
        "count": 12,
        "threshold": 100,
        "over": False,
        "chat_id": None,
    }
    svc.fail_count = True
    assert client.get("/api/v1/sync/segment-count").json() == {
        "count": 0,
        "threshold": DEFAULT_SEGMENT_WARN_THRESHOLD,
        "over": False,
        "chat_id": None,
    }

    assert client.post("/api/v1/sync/pull").json() == {
        "ok": True,
        "applied": 3,
        "segments": 1,
        "epoch": 2,
        "changed": True,
        "detail": None,
    }
    svc.fail_pull = True
    failed_pull = client.post("/api/v1/sync/pull").json()
    assert failed_pull["ok"] is False
    assert failed_pull["detail"] == "pull boom"

    assert client.post("/api/v1/sync/push").json() == {
        "ok": True,
        "pushed_ops": 4,
        "segment_uploaded": True,
        "detail": None,
    }
    svc.fail_push = True
    failed_push = client.post("/api/v1/sync/push").json()
    assert failed_push["ok"] is False
    assert failed_push["detail"] == "push boom"


def test_sync_encryption_endpoints(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env

    # Short passphrase fails schema validation (422); whitespace-only fails 400.
    assert client.put("/api/v1/sync/encryption", json={"passphrase": "short"}).status_code == 422
    assert client.put("/api/v1/sync/encryption", json={"passphrase": "        "}).status_code == 400

    # Enabling encryption delegates transactionally to configure_encryption().
    svc._status = replace(svc._status, enabled=True)
    svc.calls.clear()
    svc.configure_calls.clear()
    r = client.put("/api/v1/sync/encryption", json={"passphrase": "correct-horse-battery"})
    assert r.status_code == 200
    assert r.json()["encrypted"] is True
    assert r.json()["has_passphrase"] is True
    assert svc.calls == ["configure_encryption"]
    assert svc.configure_calls == [("correct-horse-battery", True)]

    # Rotation / join with push_snapshot=False forwards the flag cleanly.
    svc.calls.clear()
    svc.configure_calls.clear()
    r = client.put(
        "/api/v1/sync/encryption",
        json={"passphrase": "rotated-passphrase-p2", "push_snapshot": False},
    )
    assert r.status_code == 200
    assert svc.configure_calls == [("rotated-passphrase-p2", False)]

    # Wrong passphrase (SyncDecryptionError) maps to 400 Bad Request with detail.
    svc.fail_configure_encryption = SyncDecryptionError("wrong passphrase")
    r = client.put("/api/v1/sync/encryption", json={"passphrase": "wrong-passphrase-123"})
    assert r.status_code == 400
    assert r.json()["detail"] == "wrong passphrase"

    # Disallowed sync channel maps to 403 Forbidden.
    svc.fail_configure_encryption = ChatNotAllowedError("disallowed")
    r = client.put("/api/v1/sync/encryption", json={"passphrase": "correct-horse-battery"})
    assert r.status_code == 403

    # Transient Telegram failure maps to 503 without leaking internals.
    svc.fail_configure_encryption = ConnectionError("socket reset")
    r = client.put("/api/v1/sync/encryption", json={"passphrase": "correct-horse-battery"})
    assert r.status_code == 503
    assert "socket reset" not in r.json()["detail"]

    # FloodWaitError is re-raised for the global 429 Retry-After handler.
    svc.fail_configure_encryption = FloodWaitError(request=None, capture=19)
    with pytest.raises(FloodWaitError):
        client.put("/api/v1/sync/encryption", json={"passphrase": "correct-horse-battery"})
    svc.fail_configure_encryption = None

    # Disabling encryption clears status flags.
    r = client.delete("/api/v1/sync/encryption")
    assert r.status_code == 200
    assert r.json()["encrypted"] is False
    assert r.json()["has_passphrase"] is False


def test_sync_reset_epoch_and_prune_plan_endpoints(
    sync_env: tuple[TestClient, _FakeSyncService],
) -> None:
    client, svc = sync_env
    svc._status = replace(svc._status, enabled=True, encrypted=True, has_passphrase=True)

    # Prune plan returns checkpoint + prunable list and maps errors cleanly.
    r = client.post("/api/v1/sync/prune-plan")
    assert r.status_code == 200
    plan = r.json()
    assert plan["checkpoint"]["message_id"] == 50
    assert plan["prunable_count"] == 2
    assert plan["encrypted"] is True

    svc.fail_prune = ValueError("Folder sync is disabled")
    assert client.post("/api/v1/sync/prune-plan").status_code == 400
    svc.fail_prune = ChatNotAllowedError("disallowed")
    assert client.post("/api/v1/sync/prune-plan").status_code == 403
    svc.fail_prune = ConnectionError("prune offline")
    r_prune_503 = client.post("/api/v1/sync/prune-plan")
    assert r_prune_503.status_code == 503
    assert "prune offline" not in r_prune_503.json()["detail"]
    svc.fail_prune = None

    # Epoch reset endpoint.
    r = client.post("/api/v1/sync/reset-epoch")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "epoch": 2, "detail": None}
    svc.fail_reset_key = True
    assert client.post("/api/v1/sync/reset-epoch").status_code == 400
    svc.fail_reset_key = False
    svc.reject_chat = True
    assert client.post("/api/v1/sync/reset-epoch").status_code == 403
    svc.reject_chat = False
    svc.fail_reset = ConnectionError("socket reset")
    r = client.post("/api/v1/sync/reset-epoch")
    assert r.status_code == 503
    assert "socket reset" not in r.json()["detail"]
    svc.fail_reset = None


class _MemDB(Database):
    def __init__(self) -> None:
        self._engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            future=True,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
        self._sessionmaker = async_sessionmaker(self._engine, expire_on_commit=False)
        self._settings = None  # type: ignore[assignment]


class _MemStore:
    def __init__(self) -> None:
        self.value: str | None = None

    def load(self) -> str | None:
        return self.value

    def store(self, value: str) -> None:
        self.value = value.strip()

    def clear(self) -> None:
        self.value = None


class _FakeTelegram:
    def __init__(self) -> None:
        self.managed_id: int | None = None
        self.broadcast_ids: set[int] = set()
        self.segments: dict[int, list[tuple[int, str, bytes]]] = {}
        self._next_id = 1

    async def get_saved_messages(self) -> DialogInfo:
        return DialogInfo(
            chat_id=100,
            title="Saved Messages",
            is_channel=False,
            is_group=False,
            is_user=True,
            is_self=True,
            is_creator=False,
            is_public=False,
            username=None,
            unread_count=0,
        )

    async def is_allowed_chat(self, chat_id: int) -> bool:
        return chat_id == 100 or chat_id in self.broadcast_ids

    async def is_owned_broadcast_channel(self, chat_id: int) -> bool:
        return chat_id in self.broadcast_ids

    async def find_managed_sync_channel(self) -> int | None:
        return self.managed_id

    async def create_sync_channel(self, **_kwargs: object) -> int:
        self.managed_id = -100900
        self.broadcast_ids.add(self.managed_id)
        return self.managed_id

    async def list_sync_segments(
        self, chat_id: int | None = None, min_id: int = 0
    ) -> list[SyncSegment]:
        key = 100 if chat_id is None else chat_id
        now = datetime.now(UTC)
        return [
            SyncSegment(message_id=mid, file_name=name, date=now)
            for mid, name, _raw in self.segments.get(key, [])
            if mid > min_id
        ]

    async def count_sync_segments(
        self, chat_id: int | None = None, stop_at: int | None = None
    ) -> int:
        key = 100 if chat_id is None else chat_id
        n = len(self.segments.get(key, []))
        return min(n, stop_at) if stop_at is not None else n

    async def download_document_bytes(
        self, message_id: int, *, chat_id: int | None = None, **_kwargs: object
    ) -> bytes | None:
        key = 100 if chat_id is None else chat_id
        for mid, _name, raw in self.segments.get(key, []):
            if mid == message_id:
                return raw
        return None

    async def upload_file(
        self, chat_id: int, stream: BinaryIO, file_name: str, **_kwargs: object
    ) -> int:
        mid = self._next_id
        self._next_id += 1
        self.segments.setdefault(chat_id, []).append((mid, file_name, stream.read()))
        return mid


def _build_real_sync_app() -> tuple[
    FastAPI,
    _FakeTelegram,
    SyncService,
    SyncService,
    _MemStore,
    _MemStore,
    list[SyncService],
]:
    db_a, db_b = _MemDB(), _MemDB()
    tg = _FakeTelegram()
    settings_a = SettingsService(db=db_a)
    store_a, store_b = _MemStore(), _MemStore()
    sync_a = SyncService(
        db=db_a,
        reader=tg,  # type: ignore[arg-type]
        writer=tg,  # type: ignore[arg-type]
        passphrase_store=store_a,
        settings_service=settings_a,
    )
    sync_b = SyncService(
        db=db_b,
        reader=tg,  # type: ignore[arg-type]
        writer=tg,  # type: ignore[arg-type]
        passphrase_store=store_b,
        settings_service=SettingsService(db=db_b),
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        for target_db in (db_a, db_b):
            async with target_db.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        try:
            yield
        finally:
            await sync_a.cancel_scheduled()
            await sync_b.cancel_scheduled()
            await db_a.dispose()
            await db_b.dispose()

    app = FastAPI(lifespan=_lifespan)
    app.include_router(sync_router.router, prefix="/api/v1")
    active_sync: list[SyncService] = [sync_a]
    app.dependency_overrides[get_sync_service] = lambda: active_sync[0]
    app.dependency_overrides[get_settings_service] = lambda: settings_a
    return app, tg, sync_a, sync_b, store_a, store_b, active_sync


def test_sync_http_real_service_auto_channel_and_encryption_rotation() -> None:
    """End-to-end HTTP check against real SyncService + SettingsService + SQLite."""
    app, _tg, _sync_a, sync_b, store_a, store_b, active_sync = _build_real_sync_app()

    with TestClient(app) as client:
        r = client.post("/api/v1/sync/channel/auto-create")
        assert r.status_code == 200
        assert r.json() == {
            "chat_id": -100900,
            "title": SYNC_CHANNEL_TITLE,
            "created": True,
            "hidden": True,
        }
        assert client.post("/api/v1/sync/channel/auto-create").json()["created"] is False

        r = client.put(
            "/api/v1/sync/settings",
            json={"enabled": True, "auto_create_channel": True},
        )
        assert r.status_code == 200
        assert r.json()["chat_id"] == -100900
        assert r.json()["managed_chat_id"] == -100900
        assert r.json()["auto_gc_supported"] is True

        # Enable E2EE (P1) and rotate P1 -> P2 over HTTP.
        assert (
            client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-p1"}).status_code
            == 200
        )
        assert (
            client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-p2"}).status_code
            == 200
        )
        assert store_a.load() == "passphrase-p2"

        # Peer B joining over HTTP: wrong key -> 400 + rollback; right P2 -> 200.
        active_sync[0] = sync_b
        assert (
            client.put(
                "/api/v1/sync/settings",
                json={"enabled": True, "auto_create_channel": True},
            ).status_code
            == 200
        )
        bad = client.put(
            "/api/v1/sync/encryption",
            json={"passphrase": "wrong-passphrase-999", "push_snapshot": False},
        )
        assert bad.status_code == 400
        assert store_b.load() is None

        good = client.put(
            "/api/v1/sync/encryption",
            json={"passphrase": "passphrase-p2", "push_snapshot": False},
        )
        assert good.status_code == 200
        assert store_b.load() == "passphrase-p2"

        # Switching to Saved Messages disables auto_gc_supported cleanly.
        r = client.put("/api/v1/sync/settings", json={"chat_id": 0})
        assert r.status_code == 200
        assert r.json()["chat_id"] is None
        assert r.json()["auto_gc_supported"] is False
        assert r.json()["last_error"] is None


def test_sync_http_real_service_guards_and_resilience() -> None:
    """Verify real-service 403 pre-flight, post-commit read-back tolerance,
    zero-RPC segment-count on Auto-GC, and push-timer cancellation on failed pull."""
    app, tg, _sync_a, sync_b, store_a, store_b, active_sync = _build_real_sync_app()

    with TestClient(app) as client:
        assert (
            client.put(
                "/api/v1/sync/settings",
                json={"enabled": True, "auto_create_channel": True},
            ).status_code
            == 200
        )
        assert (
            client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-p1"}).status_code
            == 200
        )

        # Segment count on Auto-GC channel stays zero-RPC.
        sc_auto = client.get("/api/v1/sync/segment-count")
        assert sc_auto.status_code == 200
        assert sc_auto.json() == {
            "count": 0,
            "threshold": 0,
            "over": False,
            "chat_id": -100900,
        }

        # Post-commit read-back error during configure_encryption must not fail 503.
        orig_download = tg.download_document_bytes
        fail_readback_id = [tg._next_id]

        async def _flaky_download(
            message_id: int, *, chat_id: int | None = None, **kw: object
        ) -> bytes | None:
            if message_id in fail_readback_id:
                raise ConnectionError("read-back blip")
            return await orig_download(message_id, chat_id=chat_id, **kw)

        tg.download_document_bytes = _flaky_download  # type: ignore[method-assign]
        rot_ok = client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-p2"})
        assert rot_ok.status_code == 200
        assert rot_ok.json()["encrypted"] is True
        assert store_a.load() == "passphrase-p2"
        tg.download_document_bytes = orig_download  # type: ignore[method-assign]

        # Disallowed sync channel rejects PUT /sync/encryption with 403 before mutating creds.
        tg.broadcast_ids.discard(-100900)
        denied = client.put("/api/v1/sync/encryption", json={"passphrase": "passphrase-p3"})
        assert denied.status_code == 403
        assert store_a.load() == "passphrase-p2"
        tg.broadcast_ids.add(-100900)

        # Failed initial pull on PUT /sync/settings cancels any armed background push timer.
        active_sync[0] = sync_b
        assert (
            client.put("/api/v1/sync/settings", json={"enabled": True, "chat_id": 0}).status_code
            == 200
        )
        store_b.clear()
        segs_before = len(tg.segments[-100900])
        assert client.portal is not None
        client.portal.call(sync_b.schedule_push, 60.0)
        assert sync_b._push_handle is not None
        r_fail = client.put("/api/v1/sync/settings", json={"chat_id": -100900})
        assert r_fail.status_code == 200
        assert r_fail.json()["last_error"] is not None
        assert r_fail.json()["encrypted"] is True
        assert r_fail.json()["has_passphrase"] is False
        assert sync_b._push_handle is None
        assert len(tg.segments[-100900]) == segs_before
