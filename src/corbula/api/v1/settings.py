"""User-facing settings endpoints (download path, etc.)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from ...services.settings_service import SettingsService
from ...services.storage_service import StorageService
from ..dependencies import get_settings_service, get_storage_service
from ..schemas import (
    AuthPersistenceIn,
    AuthPersistenceOut,
    ChannelColorIn,
    ChannelColorsOut,
    ChannelOrderIn,
    ChannelOrderOut,
    DownloadsPathIn,
    DownloadsPathOut,
    HiddenChannelIn,
    HiddenChannelsOut,
    StorageLimitIn,
    StorageLimitOut,
    StorageUsageOut,
    ThemeIn,
    ThemeOut,
)

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/downloads-path", response_model=DownloadsPathOut)
async def get_downloads_path(
    service: SettingsService = Depends(get_settings_service),
) -> DownloadsPathOut:
    view = await service.get_downloads_path()
    return DownloadsPathOut(
        path=view.path, default_path=view.default_path, is_custom=view.is_custom
    )


@router.get("/auth-persistence", response_model=AuthPersistenceOut)
async def get_auth_persistence(
    service: SettingsService = Depends(get_settings_service),
) -> AuthPersistenceOut:
    view = await service.get_auth_persistence()
    return AuthPersistenceOut(days=view.days, last_login_iso=view.last_login_iso)


@router.put("/auth-persistence", response_model=AuthPersistenceOut)
async def set_auth_persistence(
    payload: AuthPersistenceIn,
    service: SettingsService = Depends(get_settings_service),
) -> AuthPersistenceOut:
    try:
        view = await service.set_auth_persistence_days(payload.days)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return AuthPersistenceOut(days=view.days, last_login_iso=view.last_login_iso)


@router.get("/storage-limit", response_model=StorageLimitOut)
async def get_storage_limit(
    service: SettingsService = Depends(get_settings_service),
) -> StorageLimitOut:
    return StorageLimitOut(limit_bytes=await service.get_storage_limit())


@router.put("/storage-limit", response_model=StorageLimitOut)
async def set_storage_limit(
    payload: StorageLimitIn,
    service: SettingsService = Depends(get_settings_service),
) -> StorageLimitOut:
    try:
        limit = await service.set_storage_limit(payload.limit_bytes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return StorageLimitOut(limit_bytes=limit)


@router.get("/storage-usage", response_model=StorageUsageOut)
async def get_storage_usage(
    service: StorageService = Depends(get_storage_service),
) -> StorageUsageOut:
    view = await service.usage()
    return StorageUsageOut(
        used_bytes=view.used_bytes,
        limit_bytes=view.limit_bytes,
        free_bytes=view.free_bytes,
        low=view.low,
        over=view.over,
    )


@router.put("/downloads-path", response_model=DownloadsPathOut)
async def set_downloads_path(
    payload: DownloadsPathIn,
    service: SettingsService = Depends(get_settings_service),
) -> DownloadsPathOut:
    try:
        view = await service.set_downloads_path(payload.path)
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid path: {exc}",
        ) from exc
    return DownloadsPathOut(
        path=view.path, default_path=view.default_path, is_custom=view.is_custom
    )


@router.get("/hidden-channels", response_model=HiddenChannelsOut)
async def get_hidden_channels(
    service: SettingsService = Depends(get_settings_service),
) -> HiddenChannelsOut:
    return HiddenChannelsOut(chat_ids=await service.get_hidden_channels())


@router.post("/hidden-channels", response_model=HiddenChannelsOut)
async def hide_channel(
    payload: HiddenChannelIn,
    service: SettingsService = Depends(get_settings_service),
) -> HiddenChannelsOut:
    chat_ids = await service.set_channel_hidden(payload.chat_id, hidden=True)
    return HiddenChannelsOut(chat_ids=chat_ids)


@router.delete("/hidden-channels", response_model=HiddenChannelsOut)
async def show_all_channels(
    service: SettingsService = Depends(get_settings_service),
) -> HiddenChannelsOut:
    return HiddenChannelsOut(chat_ids=await service.show_all_channels())


@router.delete("/hidden-channels/{chat_id}", response_model=HiddenChannelsOut)
async def unhide_channel(
    chat_id: int,
    service: SettingsService = Depends(get_settings_service),
) -> HiddenChannelsOut:
    chat_ids = await service.set_channel_hidden(chat_id, hidden=False)
    return HiddenChannelsOut(chat_ids=chat_ids)


@router.get("/channel-order", response_model=ChannelOrderOut)
async def get_channel_order(
    service: SettingsService = Depends(get_settings_service),
) -> ChannelOrderOut:
    return ChannelOrderOut(chat_ids=await service.get_channel_order())


@router.put("/channel-order", response_model=ChannelOrderOut)
async def set_channel_order(
    payload: ChannelOrderIn,
    service: SettingsService = Depends(get_settings_service),
) -> ChannelOrderOut:
    chat_ids = await service.set_channel_order(payload.chat_ids)
    return ChannelOrderOut(chat_ids=chat_ids)


@router.get("/channel-colors", response_model=ChannelColorsOut)
async def get_channel_colors(
    service: SettingsService = Depends(get_settings_service),
) -> ChannelColorsOut:
    return ChannelColorsOut(colors=await service.get_channel_colors())


@router.put("/channel-colors", response_model=ChannelColorsOut)
async def set_channel_color(
    payload: ChannelColorIn,
    service: SettingsService = Depends(get_settings_service),
) -> ChannelColorsOut:
    try:
        colors = await service.set_channel_color(payload.chat_id, payload.color)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return ChannelColorsOut(colors=colors)


@router.get("/theme", response_model=ThemeOut)
async def get_theme(
    service: SettingsService = Depends(get_settings_service),
) -> ThemeOut:
    return ThemeOut(theme=await service.get_theme())


@router.put("/theme", response_model=ThemeOut)
async def set_theme(
    payload: ThemeIn,
    service: SettingsService = Depends(get_settings_service),
) -> ThemeOut:
    try:
        theme = await service.set_theme(payload.theme)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return ThemeOut(theme=theme)
