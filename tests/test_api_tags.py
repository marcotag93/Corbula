"""Unit & HTTP tests for local tags, saved smart views, and tag-filtered search."""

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
    get_browse_service,
    get_folder_service,
    get_tag_service,
)
from corbula.api.v1 import folders as folders_router
from corbula.api.v1 import tags as tags_router
from corbula.db.session import Database
from corbula.services.browse_service import BrowseService
from corbula.services.folder_service import FolderService
from corbula.services.tag_service import TagService
from corbula.telegram.readers import MessageInfo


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


class _FakeReader:
    def __init__(self, msgs: dict[tuple[int, int], MessageInfo]) -> None:
        self._msgs = msgs

    async def resolve_messages(
        self, refs: list[tuple[int, int]], *, force_refresh: bool = False
    ) -> dict[tuple[int, int], MessageInfo]:
        return {k: self._msgs[k] for k in refs if k in self._msgs}


def _msg(chat_id: int, message_id: int, name: str, mime: str, size: int) -> MessageInfo:
    return MessageInfo(
        chat_id=chat_id,
        message_id=message_id,
        date_iso="2026-02-01",
        text=None,
        file_name=name,
        mime_type=mime,
        size=size,
        has_thumb=False,
        is_pinned=False,
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    db = _MemDatabase(f"sqlite+aiosqlite:///{tmp_path / 'tags.sqlite3'}")
    asyncio.run(db.create_all())
    msgs = {
        (10, 1): _msg(10, 1, "dune_4k.mkv", "video/x-matroska", 2 * 1024**3),
        (10, 2): _msg(10, 2, "report.pdf", "application/pdf", 5 * 1024**2),
        (20, 3): _msg(20, 3, "clip.mp4", "video/mp4", 50 * 1024**2),
    }
    folders = FolderService(db=db)
    tags = TagService(db=db)
    browse = BrowseService(
        reader=_FakeReader(msgs),  # type: ignore[arg-type]
        folders=folders,
        tags=tags,
    )
    app = FastAPI()
    app.include_router(folders_router.router, prefix="/api/v1")
    app.include_router(tags_router.router, prefix="/api/v1")
    app.dependency_overrides[get_folder_service] = lambda: folders
    app.dependency_overrides[get_tag_service] = lambda: tags
    app.dependency_overrides[get_browse_service] = lambda: browse
    try:
        with TestClient(app) as c:
            yield c
    finally:
        asyncio.run(db.dispose())


def test_tags_crud_normalization_and_search_filtering(client: TestClient) -> None:
    folder = client.post("/api/v1/folders", json={"name": "Cinema"}).json()
    client.post(f"/api/v1/folders/{folder['id']}/items", json={"chat_id": 10, "message_id": 1})
    client.post(f"/api/v1/folders/{folder['id']}/items", json={"chat_id": 10, "message_id": 2})

    # Add tags (normalized: leading '#', spaces -> '-', lowercase); (20, 3) is unbookmarked.
    r = client.post(
        "/api/v1/tags/add",
        json={
            "items": [
                {"chat_id": 10, "message_id": 1},
                {"chat_id": 20, "message_id": 3},
            ],
            "tags": ["#4K", "To Watch", "4k"],
        },
    )
    assert r.status_code == 200
    assert r.json() == {"affected": 4}

    # Re-adding is idempotent.
    r_dup = client.post(
        "/api/v1/tags/add",
        json={"items": [{"chat_id": 10, "message_id": 1}], "tags": ["4k"]},
    )
    assert r_dup.status_code == 200
    assert r_dup.json() == {"affected": 0}

    # Invalid tag rejected with 400.
    bad = client.post(
        "/api/v1/tags/add",
        json={"items": [{"chat_id": 10, "message_id": 1}], "tags": ["bad/tag!"]},
    )
    assert bad.status_code == 400

    overview = client.get("/api/v1/tags").json()
    assert overview["tags"] == [
        {"tag": "4k", "count": 2},
        {"tag": "to-watch", "count": 2},
    ]
    assert overview["by_item"]["10:1"] == ["4k", "to-watch"]
    assert overview["by_item"]["20:3"] == ["4k", "to-watch"]

    # Search filtered by tag returns both bookmarked and tagged-only items, with tags populated.
    hits = client.get("/api/v1/folders/search?tag=4k").json()["items"]
    assert {h["message"]["message_id"] for h in hits} == {1, 3}
    by_mid = {h["message"]["message_id"]: h for h in hits}
    assert by_mid[1]["folder_ids"] == [folder["id"]]
    assert by_mid[1]["tags"] == ["4k", "to-watch"]
    assert by_mid[3]["folder_ids"] == []
    assert by_mid[3]["tags"] == ["4k", "to-watch"]

    # Combine tag + min_size + kind facet.
    big_4k = client.get(f"/api/v1/folders/search?kind=video&tag=4k&min_size={1024**3}").json()[
        "items"
    ]
    assert [h["message"]["message_id"] for h in big_4k] == [1]

    # Query token '#to-watch' also matches tagged items.
    q_hits = client.get("/api/v1/folders/search?q=%23to-watch").json()["items"]
    assert {h["message"]["message_id"] for h in q_hits} == {1, 3}

    # Invalid tag filter yields empty list cleanly (no 500).
    assert client.get("/api/v1/folders/search?tag=bad/tag!").json()["items"] == []

    # Remove tag from one item.
    rem = client.post(
        "/api/v1/tags/remove",
        json={"items": [{"chat_id": 20, "message_id": 3}], "tags": ["4k", "to-watch"]},
    )
    assert rem.status_code == 200
    assert rem.json() == {"affected": 2}
    assert client.get("/api/v1/tags").json()["tags"] == [
        {"tag": "4k", "count": 1},
        {"tag": "to-watch", "count": 1},
    ]


def test_smart_views_crud_and_validation(client: TestClient) -> None:
    created = client.post(
        "/api/v1/tags/smart-views",
        json={
            "name": "Large 4K Videos",
            "query": "dune",
            "kind": "video",
            "min_size": 1024**3,
            "tags": ["#4K", "To Watch"],
            "color": "#41D3DA",
        },
    )
    assert created.status_code == 201
    sv = created.json()
    assert sv["name"] == "Large 4K Videos"
    assert sv["kind"] == "video"
    assert sv["tags"] == ["4k", "to-watch"]
    assert sv["color"] == "#41d3da"

    listed = client.get("/api/v1/tags/smart-views").json()
    assert len(listed) == 1 and listed[0]["id"] == sv["id"]

    # Partial PATCH updates only specified fields.
    patched = client.patch(
        f"/api/v1/tags/smart-views/{sv['id']}",
        json={"name": "4K Cinema", "max_size": 4 * 1024**3},
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == "4K Cinema"
    assert patched.json()["tags"] == ["4k", "to-watch"]
    assert patched.json()["max_size"] == 4 * 1024**3

    # Validation errors: inverted size bounds, null name on PATCH, unknown view ID.
    assert (
        client.post(
            "/api/v1/tags/smart-views",
            json={"name": "Bad", "min_size": 100, "max_size": 50},
        ).status_code
        == 400
    )
    assert (
        client.patch(f"/api/v1/tags/smart-views/{sv['id']}", json={"name": None}).status_code == 400
    )
    assert client.patch("/api/v1/tags/smart-views/9999", json={"name": "X"}).status_code == 404

    assert client.delete(f"/api/v1/tags/smart-views/{sv['id']}").status_code == 204
    assert client.delete(f"/api/v1/tags/smart-views/{sv['id']}").status_code == 404
    assert client.get("/api/v1/tags/smart-views").json() == []


def test_unicode_nfd_tag_normalization_and_accent_insensitive_search(client: TestClient) -> None:
    # macOS NFD ("cafe\u0301") normalizes to NFC ("caf\u00e9") and matches both plain & accented q.
    r = client.post(
        "/api/v1/tags/add",
        json={"items": [{"chat_id": 10, "message_id": 1}], "tags": ["#Cafe\u0301"]},
    )
    assert r.status_code == 200
    assert r.json() == {"affected": 1}
    assert client.get("/api/v1/tags").json()["tags"] == [{"tag": "caf\u00e9", "count": 1}]

    for query in ("cafe", "%23caf%C3%A9", "%23cafe"):
        hits = client.get(f"/api/v1/folders/search?q={query}").json()["items"]
        assert [h["message"]["message_id"] for h in hits] == [1]

    # Direct service validation rejects booleans for size bounds.
    from corbula.services.tag_service import _normalize_smart_view_fields

    with pytest.raises(ValueError, match="non-negative"):
        _normalize_smart_view_fields(name="BoolBad", min_size=True)  # type: ignore[arg-type]
