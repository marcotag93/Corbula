"""Integration test for folders API via FastAPI TestClient."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import BinaryIO

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from corbula.api.dependencies import (
    get_browse_service,
    get_folder_service,
    get_sync_service,
    get_upload_service,
)
from corbula.api.v1 import folders as folders_router
from corbula.db.models import Base
from corbula.db.session import Database
from corbula.services.browse_service import BrowseService
from corbula.services.folder_service import FolderService
from corbula.services.storage_service import StorageUsageView
from corbula.services.sync_service import SyncService
from corbula.services.upload_service import UploadService
from corbula.telegram.readers import MessageInfo


class _FakeWriter:
    def __init__(self) -> None:
        self.calls: list[tuple[int, bytes, str]] = []

    async def max_upload_size(self, refresh: bool = False) -> int:
        return 4 * 1024**3

    async def upload_file(
        self,
        chat_id: int,
        stream: BinaryIO,
        file_name: str,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        if progress is not None:
            progress(5, 5)
        self.calls.append((chat_id, stream.read(), file_name))
        return 5001


class _FakeStorage:
    def __init__(self, used: int = 0, limit: int = 0) -> None:
        self._used = used
        self._limit = limit

    async def usage(self) -> StorageUsageView:
        free = None if self._limit <= 0 else max(self._limit - self._used, 0)
        return StorageUsageView(
            used_bytes=self._used,
            limit_bytes=self._limit,
            free_bytes=free,
            low=False,
            over=self._limit > 0 and self._used >= self._limit,
        )


class _FakeReader:
    """Resolves a fixed set of (chat, msg) refs to media metadata, no Telegram."""

    def __init__(self, msgs: dict[tuple[int, int], MessageInfo]) -> None:
        self._msgs = msgs

    async def resolve_message(self, chat_id: int, message_id: int) -> MessageInfo | None:
        return self._msgs.get((chat_id, message_id))


def _msg(chat_id: int, message_id: int, name: str, mime: str) -> MessageInfo:
    return MessageInfo(
        chat_id=chat_id,
        message_id=message_id,
        date_iso="2026-01-01",
        text=None,
        file_name=name,
        mime_type=mime,
        size=1,
        has_thumb=False,
        is_pinned=False,
    )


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


def _make_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    storage: _FakeStorage,
    msgs: dict[tuple[int, int], MessageInfo] | None = None,
) -> Iterator[TestClient]:
    monkeypatch.setenv("CORBULA_DATA_DIR", str(tmp_path))
    from corbula import config as cfg

    cfg.get_settings.cache_clear()

    app = FastAPI()
    app.include_router(folders_router.router, prefix="/api/v1")

    db = _MemDatabase("sqlite+aiosqlite:///:memory:")

    async def _setup() -> None:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_setup())
    finally:
        loop.close()

    app.dependency_overrides[get_folder_service] = lambda: FolderService(db=db)
    app.dependency_overrides[get_sync_service] = lambda: SyncService(db=db)
    if msgs is not None:
        app.dependency_overrides[get_browse_service] = lambda: BrowseService(
            reader=_FakeReader(msgs),  # type: ignore[arg-type]
            folders=FolderService(db=db),
        )
    app.dependency_overrides[get_upload_service] = lambda: UploadService(
        writer=_FakeWriter(),  # type: ignore[arg-type]
        folders=FolderService(db=db),
        storage=storage,  # type: ignore[arg-type]
    )

    with TestClient(app) as c:
        yield c

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(db.dispose())
    finally:
        loop.close()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    yield from _make_client(tmp_path, monkeypatch, _FakeStorage())


def test_create_list_rename_delete(client: TestClient) -> None:
    r = client.post("/api/v1/folders", json={"name": "Videos"})
    assert r.status_code == 201
    folder = r.json()

    r = client.get("/api/v1/folders")
    assert r.status_code == 200
    assert len(r.json()) == 1

    r = client.patch(f"/api/v1/folders/{folder['id']}", json={"name": "Media"})
    assert r.status_code == 204

    r = client.delete(f"/api/v1/folders/{folder['id']}")
    assert r.status_code == 204

    r = client.get("/api/v1/folders")
    assert r.json() == []


def test_revision_advances_on_mutation(client: TestClient) -> None:
    before = client.get("/api/v1/folders/revision").json()["revision"]

    client.post("/api/v1/folders", json={"name": "Videos"})
    after = client.get("/api/v1/folders/revision").json()["revision"]
    assert after > before

    # A plain read leaves the token unchanged.
    client.get("/api/v1/folders")
    assert client.get("/api/v1/folders/revision").json()["revision"] == after


def test_add_and_remove_item(client: TestClient) -> None:
    folder = client.post("/api/v1/folders", json={"name": "Docs"}).json()
    r = client.post(
        f"/api/v1/folders/{folder['id']}/items",
        json={"chat_id": 1, "message_id": 42},
    )
    assert r.status_code == 201
    item = r.json()

    # Duplicate link -> 409
    r = client.post(
        f"/api/v1/folders/{folder['id']}/items",
        json={"chat_id": 1, "message_id": 42},
    )
    assert r.status_code == 409

    r = client.delete(f"/api/v1/folders/{folder['id']}/items/{item['id']}")
    assert r.status_code == 204


def test_move_subfolder_and_reject_cycle(client: TestClient) -> None:
    parent = client.post("/api/v1/folders", json={"name": "Parent"}).json()
    child = client.post("/api/v1/folders", json={"name": "Child", "parent_id": None}).json()

    r = client.patch(f"/api/v1/folders/{child['id']}/move", json={"parent_id": parent["id"]})
    assert r.status_code == 204

    folders = {f["id"]: f for f in client.get("/api/v1/folders").json()}
    assert folders[child["id"]]["parent_id"] == parent["id"]

    # Parent under its own child -> cycle -> 409.
    r = client.patch(f"/api/v1/folders/{parent['id']}/move", json={"parent_id": child["id"]})
    assert r.status_code == 409


def test_reorder_folders_endpoint(client: TestClient) -> None:
    a = client.post("/api/v1/folders", json={"name": "A"}).json()
    b = client.post("/api/v1/folders", json={"name": "B"}).json()
    c = client.post("/api/v1/folders", json={"name": "C"}).json()

    r = client.put(
        "/api/v1/folders/reorder",
        json={"parent_id": None, "ordered_ids": [c["id"], a["id"], b["id"]]},
    )
    assert r.status_code == 204
    order = [f["id"] for f in client.get("/api/v1/folders").json() if f["parent_id"] is None]
    assert order == [c["id"], a["id"], b["id"]]

    # Cycle -> 409: nest a parent under its own child.
    client.patch(f"/api/v1/folders/{b['id']}/move", json={"parent_id": a["id"]})
    r = client.put(
        "/api/v1/folders/reorder",
        json={"parent_id": b["id"], "ordered_ids": [a["id"]]},
    )
    assert r.status_code == 409


def test_set_color_and_validation(client: TestClient) -> None:
    folder = client.post("/api/v1/folders", json={"name": "Tinted"}).json()

    r = client.put(f"/api/v1/folders/{folder['id']}/color", json={"color": "#41d3da"})
    assert r.status_code == 204
    folders = {f["id"]: f for f in client.get("/api/v1/folders").json()}
    assert folders[folder["id"]]["color"] == "#41d3da"

    # Clearing with null restores the default.
    r = client.put(f"/api/v1/folders/{folder['id']}/color", json={"color": None})
    assert r.status_code == 204

    # Invalid hex -> 422 (schema rejects it).
    r = client.put(f"/api/v1/folders/{folder['id']}/color", json={"color": "teal"})
    assert r.status_code == 422

    r = client.put("/api/v1/folders/999/color", json={"color": "#ffffff"})
    assert r.status_code == 404


def test_clear_folder_contents(client: TestClient) -> None:
    root = client.post("/api/v1/folders", json={"name": "Root"}).json()
    child = client.post("/api/v1/folders", json={"name": "Child", "parent_id": root["id"]}).json()
    client.post(f"/api/v1/folders/{root['id']}/items", json={"chat_id": 1, "message_id": 1})
    client.post(f"/api/v1/folders/{child['id']}/items", json={"chat_id": 1, "message_id": 2})

    r = client.delete(f"/api/v1/folders/{root['id']}/items")
    assert r.status_code == 200
    body = r.json()
    assert body["removed"] == 2
    # Removed refs are returned so the client can undo the purge.
    assert {(i["folder_id"], i["chat_id"], i["message_id"]) for i in body["items"]} == {
        (root["id"], 1, 1),
        (child["id"], 1, 2),
    }

    # Folders survive the purge.
    assert len(client.get("/api/v1/folders").json()) == 2

    r = client.delete("/api/v1/folders/999/items")
    assert r.status_code == 404


def test_snapshot_delete_restore(client: TestClient) -> None:
    root = client.post("/api/v1/folders", json={"name": "Root"}).json()
    child = client.post("/api/v1/folders", json={"name": "Child", "parent_id": root["id"]}).json()
    client.post(f"/api/v1/folders/{child['id']}/items", json={"chat_id": 1, "message_id": 9})

    snap = client.get(f"/api/v1/folders/{root['id']}/snapshot")
    assert snap.status_code == 200
    body = snap.json()
    assert body["root_id"] == root["id"]
    assert len(body["folders"]) == 2

    assert client.delete(f"/api/v1/folders/{root['id']}").status_code == 204
    assert client.get("/api/v1/folders").json() == []

    restored = client.post("/api/v1/folders/restore", json=body)
    assert restored.status_code == 200
    new_snap = restored.json()
    folders = {f["name"]: f for f in client.get("/api/v1/folders").json()}
    assert set(folders) == {"Root", "Child"}
    assert folders["Child"]["parent_id"] == folders["Root"]["id"]
    # The item link is re-created against the new child folder id.
    assert {(i["folder_id"], i["message_id"]) for i in new_snap["items"]} == {
        (folders["Child"]["id"], 9),
    }

    assert client.get("/api/v1/folders/999/snapshot").status_code == 404


def test_export_import_roundtrip(client: TestClient) -> None:
    root = client.post("/api/v1/folders", json={"name": "Root"}).json()
    child = client.post("/api/v1/folders", json={"name": "Child", "parent_id": root["id"]}).json()
    client.post(f"/api/v1/folders/{child['id']}/items", json={"chat_id": 1, "message_id": 7})

    export = client.get("/api/v1/folders/export")
    assert export.status_code == 200
    body = export.json()
    assert {f["name"] for f in body["folders"]} == {"Root", "Child"}
    assert len(body["items"]) == 1

    # Re-import the same payload -> a second copy of the tree.
    res = client.post("/api/v1/folders/import", json=body)
    assert res.status_code == 200
    assert res.json() == {"folders": 2, "items": 1}
    assert len(client.get("/api/v1/folders").json()) == 4


def test_export_single_folder(client: TestClient) -> None:
    root = client.post("/api/v1/folders", json={"name": "Root"}).json()
    client.post("/api/v1/folders", json={"name": "Other"})
    client.post(f"/api/v1/folders/{root['id']}/items", json={"chat_id": 1, "message_id": 3})

    r = client.get(f"/api/v1/folders/{root['id']}/export")
    assert r.status_code == 200
    body = r.json()
    assert {f["name"] for f in body["folders"]} == {"Root"}
    assert {i["message_id"] for i in body["items"]} == {3}

    assert client.get("/api/v1/folders/999/export").status_code == 404


def test_set_upload_channel_and_upload(client: TestClient) -> None:
    folder = client.post("/api/v1/folders", json={"name": "Inbox"}).json()

    # No channel set -> upload rejected.
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert r.status_code == 409

    r = client.put(f"/api/v1/folders/{folder['id']}/upload-channel", json={"chat_id": 321})
    assert r.status_code == 204

    folders = {f["id"]: f for f in client.get("/api/v1/folders").json()}
    assert folders[folder["id"]]["upload_chat_id"] == 321

    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["chat_id"] == 321
    assert body["message_id"] == 5001
    assert body["item"]["message_id"] == 5001


def test_upload_path_sends_local_file(client: TestClient, tmp_path: Path) -> None:
    folder = client.post("/api/v1/folders", json={"name": "FromPath"}).json()
    client.put(f"/api/v1/folders/{folder['id']}/upload-channel", json={"chat_id": 321})

    src = tmp_path / "clip.mkv"
    src.write_bytes(b"payload")
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"path": str(src)},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["chat_id"] == 321
    assert body["message_id"] == 5001

    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"path": str(tmp_path / "missing.bin")},
    )
    assert r.status_code == 404

    empty = tmp_path / "empty.bin"
    empty.touch()
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"path": str(empty)},
    )
    assert r.status_code == 400


def test_upload_progress_endpoint(client: TestClient) -> None:
    # Unknown / finished token reports zeros (the client treats that as "not
    # started yet" and keeps the bar indeterminate).
    r = client.get("/api/v1/folders/upload-progress/no-such-token")
    assert r.status_code == 200
    assert r.json() == {"sent": 0, "total": 0}

    folder = client.post("/api/v1/folders", json={"name": "Prog"}).json()
    client.put(f"/api/v1/folders/{folder['id']}/upload-channel", json={"chat_id": 1})
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload?progress_token=tok-api",
        files={"file": ("a.txt", b"hello", "text/plain")},
    )
    assert r.status_code == 201
    # Token is cleaned up once the upload completes.
    assert client.get("/api/v1/folders/upload-progress/tok-api").json() == {
        "sent": 0,
        "total": 0,
    }


def test_upload_over_storage_limit_returns_507(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for over_client in _make_client(tmp_path, monkeypatch, _FakeStorage(used=100, limit=100)):
        folder = over_client.post("/api/v1/folders", json={"name": "Full"}).json()
        over_client.put(f"/api/v1/folders/{folder['id']}/upload-channel", json={"chat_id": 9})
        r = over_client.post(
            f"/api/v1/folders/{folder['id']}/upload",
            files={"file": ("a.txt", b"hello", "text/plain")},
        )
        assert r.status_code == 507


def test_library_search_across_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    msgs = {
        (10, 1): _msg(10, 1, "holiday.mp4", "video/mp4"),
        (10, 2): _msg(10, 2, "invoice.pdf", "application/pdf"),
    }
    for c in _make_client(tmp_path, monkeypatch, _FakeStorage(), msgs=msgs):
        a = c.post("/api/v1/folders", json={"name": "A"}).json()
        b = c.post("/api/v1/folders", json={"name": "B"}).json()
        c.post(f"/api/v1/folders/{a['id']}/items", json={"chat_id": 10, "message_id": 1})
        c.post(f"/api/v1/folders/{b['id']}/items", json={"chat_id": 10, "message_id": 2})

        # The literal /search path resolves ahead of /{folder_id}.
        r = c.get("/api/v1/folders/search", params={"q": "holiday"})
        assert r.status_code == 200
        items = r.json()["items"]
        assert len(items) == 1
        assert items[0]["message"]["message_id"] == 1
        assert items[0]["folder_ids"] == [a["id"]]

        # Empty query returns the whole library.
        all_hits = c.get("/api/v1/folders/search").json()["items"]
        assert {i["message"]["message_id"] for i in all_hits} == {1, 2}
