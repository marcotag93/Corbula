"""Chat & message browsing endpoints."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Query, status

from ...services.browse_service import BrowseService
from ...telegram.readers import ChatNotAllowedError
from ..dependencies import get_browse_service
from ..schemas import ChatOut, ChatPageOut, MessageOut

router = APIRouter(prefix="/chats", tags=["chats"])


@router.get("", response_model=list[ChatOut])
async def list_chats(
    limit: int = Query(default=200, ge=1, le=500),
    refresh: bool = Query(default=False),
    service: BrowseService = Depends(get_browse_service),
) -> list[ChatOut]:
    chats = await service.list_chats(limit=limit, force_refresh=refresh)
    return [ChatOut(**asdict(c)) for c in chats]


@router.get("/saved-messages", response_model=ChatOut | None)
async def get_saved_messages(
    service: BrowseService = Depends(get_browse_service),
) -> ChatOut | None:
    info = await service.get_saved_messages()
    if info is None:
        return None
    return ChatOut(**asdict(info))


@router.get("/{chat_id}/messages", response_model=ChatPageOut)
async def list_messages(
    chat_id: int,
    offset_id: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    media_only: bool = Query(default=True),
    search: str | None = Query(default=None, max_length=256),
    service: BrowseService = Depends(get_browse_service),
) -> ChatPageOut:
    try:
        page = await service.list_chat_page(
            chat_id=chat_id,
            offset_id=offset_id,
            limit=limit,
            media_only=media_only,
            search=search,
        )
    except ChatNotAllowedError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from None
    return ChatPageOut(
        items=[MessageOut(**asdict(m)) for m in page.items],
        next_offset_id=page.next_offset_id,
    )
