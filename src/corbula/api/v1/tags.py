"""Local item tags and saved smart filter views endpoints."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from ...services.tag_service import TagService
from ..dependencies import get_tag_service
from ..schemas import (
    BulkTagIn,
    BulkTagOut,
    SmartViewIn,
    SmartViewOut,
    SmartViewUpdateIn,
    TagCountOut,
    TagsOverviewOut,
)

router = APIRouter(prefix="/tags", tags=["tags"])


@router.get("", response_model=TagsOverviewOut)
async def list_tags(service: TagService = Depends(get_tag_service)) -> TagsOverviewOut:
    overview = await service.list_overview()
    return TagsOverviewOut(
        tags=[TagCountOut(**asdict(t)) for t in overview.tags],
        by_item=overview.by_item,
    )


@router.post("/add", response_model=BulkTagOut)
async def add_tags(
    payload: BulkTagIn,
    service: TagService = Depends(get_tag_service),
) -> BulkTagOut:
    try:
        added = await service.add_tags(
            [(i.chat_id, i.message_id) for i in payload.items], payload.tags
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return BulkTagOut(affected=len(added))


@router.post("/remove", response_model=BulkTagOut)
async def remove_tags(
    payload: BulkTagIn,
    service: TagService = Depends(get_tag_service),
) -> BulkTagOut:
    try:
        removed = await service.remove_tags(
            [(i.chat_id, i.message_id) for i in payload.items], payload.tags
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return BulkTagOut(affected=len(removed))


@router.get("/smart-views", response_model=list[SmartViewOut])
async def list_smart_views(service: TagService = Depends(get_tag_service)) -> list[SmartViewOut]:
    views = await service.list_smart_views()
    return [SmartViewOut(**asdict(v)) for v in views]


@router.post("/smart-views", response_model=SmartViewOut, status_code=status.HTTP_201_CREATED)
async def create_smart_view(
    payload: SmartViewIn,
    service: TagService = Depends(get_tag_service),
) -> SmartViewOut:
    try:
        view = await service.create_smart_view(
            name=payload.name,
            query=payload.query,
            kind=payload.kind,
            min_size=payload.min_size,
            max_size=payload.max_size,
            tags=payload.tags,
            color=payload.color,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return SmartViewOut(**asdict(view))


@router.patch("/smart-views/{view_id}", response_model=SmartViewOut)
async def update_smart_view(
    view_id: int,
    payload: SmartViewUpdateIn,
    service: TagService = Depends(get_tag_service),
) -> SmartViewOut:
    fields = payload.model_fields_set
    kwargs: dict[str, Any] = {}
    for field_name in ("name", "query", "kind", "min_size", "max_size", "tags", "color"):
        if field_name in fields:
            kwargs[field_name] = getattr(payload, field_name)
    try:
        updated = await service.update_smart_view(view_id, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if updated is None:
        raise HTTPException(status_code=404, detail="Smart view not found")
    return SmartViewOut(**asdict(updated))


@router.delete("/smart-views/{view_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_smart_view(
    view_id: int,
    service: TagService = Depends(get_tag_service),
) -> None:
    if not await service.delete_smart_view(view_id):
        raise HTTPException(status_code=404, detail="Smart view not found")
