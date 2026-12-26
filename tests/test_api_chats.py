"""HTTP tests for /api/v1/chats endpoints with a fake BrowseService."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from corbula.api.dependencies import get_browse_service
from corbula.api.v1 import chats as chats_router
from corbula.services.browse_service import BrowseService
from corbula.telegram.readers import (
    ChatNotAllowedError,
    DialogInfo,
    MessageInfo,
    MessagePage,
    TelegramReader,
)


def _dialog(chat_id: int, title: str, *, is_self: bool = False) -> DialogInfo:
    return DialogInfo(
        chat_id=chat_id,
        title=title,
        is_channel=not is_self,
        is_group=False,
        is_user=is_self,
        is_self=is_self,
        is_creator=not is_self,
        is_public=False,
        username=None,
        unread_count=0,
    )


def _message(chat_id: int, message_id: int, file_name: str) -> MessageInfo:
    return MessageInfo(
        chat_id=chat_id,
        message_id=message_id,
        date_iso="2026-01-01T00:00:00+00:00",
        text=None,
        file_name=file_name,
        mime_type="video/mp4",
        size=1024,
        has_thumb=True,
        is_pinned=False,
    )


class _FakeBrowseService:
    def __init__(self) -> None:
        self.saved: DialogInfo | None = _dialog(1, "Saved Messages", is_self=True)
        self.dialogs: list[DialogInfo] = [_dialog(-100, "Owned Channel")]
        self.last_list_chats: dict[str, object] = {}
        self.last_page_args: dict[str, object] = {}
        self.reject_chat_id: int | None = None

    async def list_chats(self, limit: int = 200, force_refresh: bool = False) -> list[DialogInfo]:
        self.last_list_chats = {"limit": limit, "force_refresh": force_refresh}
        return self.dialogs

    async def get_saved_messages(self) -> DialogInfo | None:
        return self.saved

    async def list_chat_page(
        self,
        chat_id: int,
        offset_id: int = 0,
        limit: int = 50,
        media_only: bool = True,
        search: str | None = None,
    ) -> MessagePage:
        if self.reject_chat_id == chat_id:
            raise ChatNotAllowedError("Chat is not an owned channel or Saved Messages")
        self.last_page_args = {
            "chat_id": chat_id,
            "offset_id": offset_id,
            "limit": limit,
            "media_only": media_only,
            "search": search,
        }
        return MessagePage(items=[_message(chat_id, 42, "clip.mp4")], next_offset_id=41)


@pytest.fixture
def chats_env() -> Iterator[tuple[TestClient, _FakeBrowseService]]:
    svc = _FakeBrowseService()
    app = FastAPI()
    app.include_router(chats_router.router, prefix="/api/v1")
    app.dependency_overrides[get_browse_service] = lambda: svc
    with TestClient(app) as client:
        yield client, svc


def test_list_chats_forwards_query_params(
    chats_env: tuple[TestClient, _FakeBrowseService],
) -> None:
    client, svc = chats_env
    r = client.get("/api/v1/chats", params={"limit": 25, "refresh": "true"})
    assert r.status_code == 200
    assert svc.last_list_chats == {"limit": 25, "force_refresh": True}
    assert [c["chat_id"] for c in r.json()] == [-100]


def test_saved_messages_present_and_none(
    chats_env: tuple[TestClient, _FakeBrowseService],
) -> None:
    client, svc = chats_env
    r = client.get("/api/v1/chats/saved-messages")
    assert r.status_code == 200
    assert r.json()["is_self"] is True

    svc.saved = None
    r = client.get("/api/v1/chats/saved-messages")
    assert r.status_code == 200
    assert r.json() is None


def test_list_messages_forwards_paging_and_search(
    chats_env: tuple[TestClient, _FakeBrowseService],
) -> None:
    client, svc = chats_env
    r = client.get(
        "/api/v1/chats/-100/messages",
        params={"offset_id": 100, "limit": 10, "media_only": "false", "search": "clip"},
    )
    assert r.status_code == 200
    assert svc.last_page_args == {
        "chat_id": -100,
        "offset_id": 100,
        "limit": 10,
        "media_only": False,
        "search": "clip",
    }
    body = r.json()
    assert body["next_offset_id"] == 41
    assert [m["message_id"] for m in body["items"]] == [42]

    svc.reject_chat_id = 777
    assert client.get("/api/v1/chats/777/messages").status_code == 403


@pytest.mark.asyncio
async def test_browse_service_enforces_allowed_chat() -> None:
    class _StubReader:
        def __init__(self) -> None:
            self.pages_requested: list[int] = []

        async def is_allowed_chat(self, chat_id: int) -> bool:
            return chat_id in {1, -100}

        async def list_chat_page(self, chat_id: int, **_kwargs: object) -> MessagePage:
            self.pages_requested.append(chat_id)
            return MessagePage(items=[], next_offset_id=0)

    reader = _StubReader()
    svc = BrowseService(reader=reader)  # type: ignore[arg-type]

    await svc.list_chat_page(-100)
    assert reader.pages_requested == [-100]

    with pytest.raises(ChatNotAllowedError):
        await svc.list_chat_page(999)
    assert reader.pages_requested == [-100]


@pytest.mark.asyncio
async def test_reader_is_allowed_chat_caches_and_refreshes_once_on_miss() -> None:
    class _FakeEntity:
        def __init__(self, *, creator: bool = False, is_self: bool = False) -> None:
            self.creator = creator
            self.is_self = is_self
            self.username = None

    class _FakeDialog:
        def __init__(
            self,
            chat_id: int,
            *,
            is_channel: bool,
            is_group: bool = False,
            creator: bool = False,
        ) -> None:
            self.id = chat_id
            self.name = f"chat-{chat_id}"
            self.is_channel = is_channel
            self.is_group = is_group
            self.is_user = not is_channel and not is_group
            self.entity = _FakeEntity(creator=creator)
            self.unread_count = 0

    class _FakeClient:
        def __init__(self) -> None:
            self.dialog_scans = 0
            self.dialogs: list[_FakeDialog] = [
                _FakeDialog(-100, is_channel=True, creator=True),
                _FakeDialog(-200, is_channel=True, creator=False),
                _FakeDialog(500, is_channel=False, is_group=False),
            ]

        async def get_me(self) -> object:
            return type("Me", (), {"id": 42, "username": "me"})()

        async def iter_dialogs(self, limit: int = 200) -> object:
            self.dialog_scans += 1
            for d in list(self.dialogs):
                yield d

    from corbula.telegram.client import FloodGate

    class _FakeManager:
        def __init__(self, client: _FakeClient) -> None:
            self._client = client
            self.flood_gate = FloodGate()

        async def get(self) -> _FakeClient:
            return self._client

    client = _FakeClient()
    reader = TelegramReader(manager=_FakeManager(client))  # type: ignore[arg-type]

    # Saved Messages is allowed without scanning dialogs.
    assert await reader.is_allowed_chat(42) is True
    assert client.dialog_scans == 0

    # Owned broadcast channel allowed; non-owned channel & DM rejected (1 cold scan).
    assert await reader.is_allowed_chat(-100) is True
    assert client.dialog_scans == 1
    assert await reader.is_allowed_chat(-100) is True  # warm cache hit -> no extra scan
    assert client.dialog_scans == 1

    # Newly created channel discovered via single forced refresh on warm cache miss.
    client.dialogs.append(_FakeDialog(-300, is_channel=True, creator=True))
    assert await reader.is_allowed_chat(-300) is True
    assert client.dialog_scans == 2

    # Foreign DM stays rejected.
    assert await reader.is_allowed_chat(500) is False
    assert await reader.is_allowed_chat(-200) is False

    # clear_cache resets self id and dialog caches.
    reader.clear_cache()
    assert reader._self_chat_id is None
    assert reader._dialogs_cache == {}
