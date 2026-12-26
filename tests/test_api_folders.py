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
    get_reader,
    get_sync_service,
    get_upload_service,
)
from corbula.api.v1 import folders as folders_router
from corbula.db.models import Base
from corbula.db.session import Database
from corbula.services.browse_service import BrowseService
from corbula.services.folder_service import FolderService
from corbula.services.picker_tokens import issue_upload_token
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

    def invalidate(self) -> None:
        return None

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

    def __init__(
        self,
        msgs: dict[tuple[int, int], MessageInfo] | None = None,
        allowed_chats: set[int] | None = None,
    ) -> None:
        self._msgs = msgs or {}
        self._allowed_chats = allowed_chats

    async def resolve_message(self, chat_id: int, message_id: int) -> MessageInfo | None:
        return self._msgs.get((chat_id, message_id))

    async def is_allowed_chat(self, chat_id: int) -> bool:
        if self._allowed_chats is None:
            return True
        return chat_id in self._allowed_chats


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
    allowed_chats: set[int] | None = None,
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

    reader = _FakeReader(msgs, allowed_chats=allowed_chats)
    app.dependency_overrides[get_folder_service] = lambda: FolderService(db=db)
    app.dependency_overrides[get_sync_service] = lambda: SyncService(db=db)
    app.dependency_overrides[get_reader] = lambda: reader
    if msgs is not None:
        app.dependency_overrides[get_browse_service] = lambda: BrowseService(
            reader=reader,  # type: ignore[arg-type]
            folders=FolderService(db=db),
        )
    app.dependency_overrides[get_upload_service] = lambda: UploadService(
        writer=_FakeWriter(),  # type: ignore[arg-type]
        folders=FolderService(db=db),
        storage=storage,  # type: ignore[arg-type]
        reader=reader,  # type: ignore[arg-type]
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


def test_upload_path_redeems_single_use_token(client: TestClient, tmp_path: Path) -> None:
    folder = client.post("/api/v1/folders", json={"name": "FromPath"}).json()
    client.put(f"/api/v1/folders/{folder['id']}/upload-channel", json={"chat_id": 321})

    src = tmp_path / "clip.mkv"
    src.write_bytes(b"payload")
    token = issue_upload_token(src)
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"token": token},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["chat_id"] == 321
    assert body["message_id"] == 5001

    # Reusing a consumed token or passing a raw path is rejected.
    reused = client.post(f"/api/v1/folders/{folder['id']}/upload-path", json={"token": token})
    assert reused.status_code == 403
    assert (
        client.post(
            f"/api/v1/folders/{folder['id']}/upload-path", json={"token": "bogus-token"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/folders/{folder['id']}/upload-path", json={"path": str(src)}
        ).status_code
        == 422
    )

    missing_token = issue_upload_token(tmp_path / "missing.bin")
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"token": missing_token},
    )
    assert r.status_code == 404

    empty = tmp_path / "empty.bin"
    empty.touch()
    empty_token = issue_upload_token(empty)
    r = client.post(
        f"/api/v1/folders/{folder['id']}/upload-path",
        json={"token": empty_token},
    )
    assert r.status_code == 400


def test_disallowed_upload_channel_returns_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for c in _make_client(tmp_path, monkeypatch, _FakeStorage(), allowed_chats={100}):
        folder = c.post("/api/v1/folders", json={"name": "Scoped"}).json()
        url = f"/api/v1/folders/{folder['id']}/upload-channel"
        assert c.put(url, json={"chat_id": 999}).status_code == 403
        assert c.put(url, json={"chat_id": 100}).status_code == 204
        # Clearing back to None (inherit) is always permitted.
        assert c.put(url, json={"chat_id": None}).status_code == 204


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


def test_library_search_facets_filter_before_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    msgs = {
        (10, 1): MessageInfo(
            chat_id=10,
            message_id=1,
            date_iso="2026-01-01",
            text=None,
            file_name="old_movie.mkv",
            mime_type="video/x-matroska",
            size=600 * 1024 * 1024,
            has_thumb=False,
            is_pinned=False,
        ),
        (10, 2): MessageInfo(
            chat_id=10,
            message_id=2,
            date_iso="2026-01-02",
            text=None,
            file_name="small_clip.mp4",
            mime_type="video/mp4",
            size=10 * 1024 * 1024,
            has_thumb=False,
            is_pinned=False,
        ),
        (10, 3): MessageInfo(
            chat_id=10,
            message_id=3,
            date_iso="2026-01-03",
            text=None,
            file_name="newest_photo.jpg",
            mime_type="image/jpeg",
            size=5 * 1024 * 1024,
            has_thumb=False,
            is_pinned=False,
        ),
    }
    for c in _make_client(tmp_path, monkeypatch, _FakeStorage(), msgs=msgs):
        a = c.post("/api/v1/folders", json={"name": "Cinema"}).json()
        b = c.post("/api/v1/folders", json={"name": "Favs"}).json()
        for mid in (1, 2, 3):
            c.post(f"/api/v1/folders/{a['id']}/items", json={"chat_id": 10, "message_id": mid})
        c.post(f"/api/v1/folders/{b['id']}/items", json={"chat_id": 10, "message_id": 1})

        # Empty q + kind + min_size + tight limit=1 must filter BEFORE truncating.
        r = c.get(
            "/api/v1/folders/search",
            params={"kind": "video", "min_size": 500 * 1024 * 1024, "limit": 1},
        )
        assert r.status_code == 200
        hits = r.json()["items"]
        assert len(hits) == 1
        assert hits[0]["message"]["message_id"] == 1
        assert sorted(hits[0]["folder_ids"]) == sorted([a["id"], b["id"]])


def test_broken_links_cleanup_and_relink_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    msgs = {(10, 1): _msg(10, 1, "alive.mp4", "video/mp4")}
    for c in _make_client(tmp_path, monkeypatch, _FakeStorage(), msgs=msgs):
        folder = c.post("/api/v1/folders", json={"name": "Watchlist"}).json()
        fid = folder["id"]
        c.post(f"/api/v1/folders/{fid}/items", json={"chat_id": 10, "message_id": 1})
        c.post(f"/api/v1/folders/{fid}/items", json={"chat_id": 10, "message_id": 999})

        before = c.get(f"/api/v1/folders/{fid}").json()
        assert [m["message_id"] for m in before["items"]] == [1]
        assert [(m["chat_id"], m["message_id"]) for m in before["missing"]] == [(10, 999)]

        assert c.delete(f"/api/v1/folders/{fid}/messages/10/999").status_code == 204
        after = c.get(f"/api/v1/folders/{fid}").json()
        assert after["missing"] == []

        # Undo re-links the broken bookmark cleanly.
        relinked = c.post(f"/api/v1/folders/{fid}/items", json={"chat_id": 10, "message_id": 999})
        assert relinked.status_code == 201
        restored = c.get(f"/api/v1/folders/{fid}").json()
        assert [(m["chat_id"], m["message_id"]) for m in restored["missing"]] == [(10, 999)]


def test_folder_stats_and_refresh_query_param(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    msgs = {
        (10, 1): MessageInfo(
            chat_id=10,
            message_id=1,
            date_iso="2026-01-01",
            text=None,
            file_name="a.mp4",
            mime_type="video/mp4",
            size=400,
            has_thumb=False,
            is_pinned=False,
        ),
        (10, 2): MessageInfo(
            chat_id=10,
            message_id=2,
            date_iso="2026-01-01",
            text=None,
            file_name="b.mp4",
            mime_type="video/mp4",
            size=600,
            has_thumb=False,
            is_pinned=False,
        ),
    }
    for c in _make_client(tmp_path, monkeypatch, _FakeStorage(), msgs=msgs):
        a = c.post("/api/v1/folders", json={"name": "A"}).json()
        b = c.post("/api/v1/folders", json={"name": "Empty"}).json()
        c.post(f"/api/v1/folders/{a['id']}/items", json={"chat_id": 10, "message_id": 1})
        c.post(f"/api/v1/folders/{a['id']}/items", json={"chat_id": 10, "message_id": 2})
        c.post(f"/api/v1/folders/{a['id']}/items", json={"chat_id": 10, "message_id": 999})

        r = c.get("/api/v1/folders/stats")
        assert r.status_code == 200
        by_id = {entry["folder_id"]: entry for entry in r.json()["folders"]}
        assert by_id[a["id"]] == {"folder_id": a["id"], "count": 2, "bytes": 1000}
        assert by_id[b["id"]] == {"folder_id": b["id"], "count": 0, "bytes": 0}

        refreshed = c.get(f"/api/v1/folders/{a['id']}?refresh=true")
        assert refreshed.status_code == 200
        assert len(refreshed.json()["items"]) == 2
        assert len(refreshed.json()["missing"]) == 1


def test_folder_validation_404_vs_409_and_malformed_import_restore(client: TestClient) -> None:
    # Missing parent on create -> 404 (not 500).
    assert (
        client.post("/api/v1/folders", json={"name": "Bad", "parent_id": 9999}).status_code == 404
    )

    # Missing folder on link -> 404 (distinct from duplicate -> 409).
    assert (
        client.post("/api/v1/folders/9999/items", json={"chat_id": 1, "message_id": 2}).status_code
        == 404
    )

    # DELETE /{folder_id}/items/{item_id} verifies folder_id ownership.
    a = client.post("/api/v1/folders", json={"name": "A"}).json()
    b = client.post("/api/v1/folders", json={"name": "B"}).json()
    item = client.post(
        f"/api/v1/folders/{a['id']}/items", json={"chat_id": 1, "message_id": 2}
    ).json()
    assert client.delete(f"/api/v1/folders/{b['id']}/items/{item['id']}").status_code == 404
    assert client.delete(f"/api/v1/folders/{a['id']}/items/{item['id']}").status_code == 204

    # Cyclic import/restore -> 400; invalid color/name in SnapshotFolderOut -> 422.
    cyclic = {
        "folders": [
            {"id": 1, "parent_id": 2, "name": "A"},
            {"id": 2, "parent_id": 1, "name": "B"},
        ],
        "items": [],
    }
    assert client.post("/api/v1/folders/import", json=cyclic).status_code == 400
    assert client.post("/api/v1/folders/restore", json={"root_id": 1, **cyclic}).status_code == 400

    bad_color = {
        "folders": [{"id": 1, "parent_id": None, "name": "A", "color": "not-hex"}],
        "items": [],
    }
    assert client.post("/api/v1/folders/import", json=bad_color).status_code == 422
    bad_name = {"folders": [{"id": 1, "parent_id": None, "name": ""}], "items": []}
    assert client.post("/api/v1/folders/import", json=bad_name).status_code == 422


def test_bulk_link_move_and_unlink_atomic_and_chunked(client: TestClient) -> None:
    src = client.post("/api/v1/folders", json={"name": "Source"}).json()
    dst = client.post("/api/v1/folders", json={"name": "Target"}).json()
    refs = [{"chat_id": 10, "message_id": i} for i in range(1, 520)]

    # Bulk link handles > 500 items cleanly and deduplicates inputs.
    rev_before = client.get("/api/v1/folders/revision").json()["revision"]
    r_link = client.post(
        "/api/v1/folders/items/bulk-link",
        json={"folder_id": src["id"], "items": [*refs, refs[0]]},
    )
    assert r_link.status_code == 200
    assert r_link.json()["count"] == 519
    assert client.get("/api/v1/folders/revision").json()["revision"] == rev_before + 1

    # Pre-link one item into dst so bulk-move returns exact deltas without failing.
    client.post(f"/api/v1/folders/{dst['id']}/items", json={"chat_id": 10, "message_id": 1})
    r_move = client.post(
        "/api/v1/folders/items/bulk-move",
        json={
            "source_folder_id": src["id"],
            "target_folder_id": dst["id"],
            "items": [
                {"chat_id": 10, "message_id": 1},
                {"chat_id": 10, "message_id": 2},
                {"chat_id": 10, "message_id": 9999},
            ],
        },
    )
    assert r_move.status_code == 200
    body = r_move.json()
    assert body["linked"] == [{"chat_id": 10, "message_id": 2}]
    assert body["unlinked"] == [
        {"chat_id": 10, "message_id": 1},
        {"chat_id": 10, "message_id": 2},
    ]

    # Same-folder move is a no-op; missing folders return 404.
    r_same = client.post(
        "/api/v1/folders/items/bulk-move",
        json={
            "source_folder_id": dst["id"],
            "target_folder_id": dst["id"],
            "items": [{"chat_id": 10, "message_id": 1}],
        },
    )
    assert r_same.status_code == 200
    assert r_same.json()["linked"] == [] and r_same.json()["unlinked"] == []
    assert (
        client.post(
            "/api/v1/folders/items/bulk-link",
            json={"folder_id": 9999, "items": [{"chat_id": 10, "message_id": 1}]},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/folders/items/bulk-move",
            json={
                "source_folder_id": src["id"],
                "target_folder_id": 9999,
                "items": [{"chat_id": 10, "message_id": 3}],
            },
        ).status_code
        == 404
    )

    # Bulk unlink removes all remaining items from src in one call.
    r_unlink = client.post(
        "/api/v1/folders/items/bulk-unlink",
        json={"folder_id": src["id"], "items": refs},
    )
    assert r_unlink.status_code == 200
    assert r_unlink.json()["count"] == 517
    assert (
        client.post(
            "/api/v1/folders/items/bulk-unlink",
            json={"folder_id": 9999, "items": [{"chat_id": 10, "message_id": 1}]},
        ).status_code
        == 404
    )
