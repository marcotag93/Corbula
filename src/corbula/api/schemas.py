"""Pydantic request/response schemas for the local HTTP API."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..services.settings_service import MAX_STORAGE_LIMIT_BYTES


class AppInfoOut(BaseModel):
    name: str
    version: str


class StartAuthIn(BaseModel):
    phone: str = Field(min_length=4, max_length=32, examples=["+15551234567"])


class SubmitCodeIn(BaseModel):
    code: str = Field(min_length=3, max_length=16)


class SubmitPasswordIn(BaseModel):
    password: str = Field(min_length=1, max_length=512)


class AuthStatusOut(BaseModel):
    state: str


class CredentialsIn(BaseModel):
    api_id: int = Field(gt=0)
    api_hash: str = Field(min_length=16, max_length=64)


class ChatOut(BaseModel):
    chat_id: int
    title: str
    is_channel: bool
    is_group: bool
    is_user: bool
    is_self: bool
    is_creator: bool
    is_public: bool
    username: str | None = None
    unread_count: int


class MessageOut(BaseModel):
    chat_id: int
    message_id: int
    date_iso: str
    text: str | None = None
    file_name: str | None = None
    mime_type: str | None = None
    size: int | None = None
    has_thumb: bool
    is_pinned: bool


class ChatPageOut(BaseModel):
    items: list[MessageOut]
    next_offset_id: int


class FolderIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    parent_id: int | None = None
    icon: str | None = Field(default=None, max_length=64)


class FolderRenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)


class FolderOut(BaseModel):
    id: int
    parent_id: int | None
    name: str
    icon: str | None
    sort_order: int
    upload_chat_id: int | None = None
    color: str | None = None


class FolderColorIn(BaseModel):
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")


class FolderRevisionOut(BaseModel):
    revision: int


class SyncStatusOut(BaseModel):
    enabled: bool
    device_id: str
    device_name: str
    epoch: int
    high_watermark: int
    pending_ops: int
    last_synced_at: str | None = None
    chat_id: int | None = None  # None = Saved Messages
    warn_threshold: int = 0


class SyncSettingsIn(BaseModel):
    enabled: bool | None = None
    device_name: str | None = Field(default=None, max_length=64)
    chat_id: int | None = None  # 0 / null = Saved Messages
    warn_threshold: int | None = Field(default=None, ge=0)


class SyncPullOut(BaseModel):
    ok: bool
    applied: int = 0
    segments: int = 0
    epoch: int = 0
    detail: str | None = None


class SyncPushOut(BaseModel):
    ok: bool
    pushed_ops: int = 0
    segment_uploaded: bool = False
    detail: str | None = None


class SyncSegmentCountOut(BaseModel):
    count: int
    threshold: int
    over: bool
    chat_id: int | None = None  # None = Saved Messages


class RemovedItemOut(BaseModel):
    folder_id: int
    chat_id: int
    message_id: int


class FolderClearOut(BaseModel):
    removed: int
    items: list[RemovedItemOut] = []


class SnapshotFolderOut(BaseModel):
    id: int
    parent_id: int | None
    name: str
    icon: str | None = None
    sort_order: int = 0
    upload_chat_id: int | None = None
    color: str | None = None


class FolderSnapshotOut(BaseModel):
    root_id: int
    folders: list[SnapshotFolderOut]
    items: list[RemovedItemOut]


class LibraryExportOut(BaseModel):
    version: int = 1
    folders: list[SnapshotFolderOut]
    items: list[RemovedItemOut]


class LibraryImportResultOut(BaseModel):
    folders: int
    items: int


class FolderMoveIn(BaseModel):
    parent_id: int | None = None
    sort_order: int = Field(default=0, ge=0)


class FolderReorderIn(BaseModel):
    parent_id: int | None = None
    ordered_ids: list[int] = Field(min_length=1)


class FolderUploadChannelIn(BaseModel):
    chat_id: int | None = None


class FolderItemIn(BaseModel):
    chat_id: int
    message_id: int


class FolderItemOut(BaseModel):
    id: int
    folder_id: int
    chat_id: int
    message_id: int


class FolderListingOut(BaseModel):
    folder_id: int
    items: list[MessageOut]
    missing: list[FolderItemOut]


class LibrarySearchHitOut(BaseModel):
    message: MessageOut
    folder_ids: list[int]


class LibrarySearchOut(BaseModel):
    items: list[LibrarySearchHitOut]


class UploadResultOut(BaseModel):
    chat_id: int
    message_id: int
    item: FolderItemOut | None = None


class UploadProgressOut(BaseModel):
    sent: int
    total: int


class UploadPathIn(BaseModel):
    path: str


class LocalFileOut(BaseModel):
    name: str
    size: int
    mtime_iso: str


class LocalFileIn(BaseModel):
    name: str


class MediaTrackOut(BaseModel):
    index: int
    kind: str
    codec: str | None = None
    language: str | None = None
    title: str | None = None
    default: bool = False


class MediaTracksOut(BaseModel):
    audio: list[MediaTrackOut] = []
    subtitle: list[MediaTrackOut] = []
    duration: float | None = None


class DownloadIn(BaseModel):
    chat_id: int
    message_id: int
    file_name: str | None = None


class DownloadOut(BaseModel):
    id: str
    chat_id: int
    message_id: int
    dest_path: str
    status: str
    received: int
    total: int
    error: str | None = None


class DownloadsPathIn(BaseModel):
    path: str | None = Field(default=None, max_length=4096)


class DownloadsPathOut(BaseModel):
    path: str
    default_path: str
    is_custom: bool


class AuthPersistenceIn(BaseModel):
    days: int = Field(ge=0, le=365)


class AuthPersistenceOut(BaseModel):
    days: int
    last_login_iso: str | None = None


class StorageLimitIn(BaseModel):
    limit_bytes: int = Field(ge=0, le=MAX_STORAGE_LIMIT_BYTES)


class StorageLimitOut(BaseModel):
    limit_bytes: int


class StorageUsageOut(BaseModel):
    used_bytes: int
    limit_bytes: int
    free_bytes: int | None = None
    low: bool
    over: bool


class HiddenChannelIn(BaseModel):
    chat_id: int


class HiddenChannelsOut(BaseModel):
    chat_ids: list[int]


class ChannelOrderIn(BaseModel):
    chat_ids: list[int]


class ChannelOrderOut(BaseModel):
    chat_ids: list[int]


class ChannelColorIn(BaseModel):
    chat_id: int
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")


class ChannelColorsOut(BaseModel):
    colors: dict[str, str]


class ThemeIn(BaseModel):
    theme: str = Field(pattern="^(light|dark)$")


class ThemeOut(BaseModel):
    theme: str


class MountIn(BaseModel):
    drive: str | None = Field(default=None, max_length=255)


class MountStatusOut(BaseModel):
    available: bool
    mounted: bool
    mountpoint: str | None = None
    default_mountpoint: str | None = None


class MountNoticesOut(BaseModel):
    notices: list[str]


class SecurityStatusOut(BaseModel):
    passcode_set: bool
    lock_timeout_minutes: int


class PasscodeSetIn(BaseModel):
    passcode: str = Field(min_length=4, max_length=128)
    current: str | None = Field(default=None, max_length=128)


class PasscodeVerifyIn(BaseModel):
    passcode: str = Field(min_length=1, max_length=128)


class PasscodeVerifyOut(BaseModel):
    ok: bool


class PasscodeDisableIn(BaseModel):
    current: str = Field(min_length=1, max_length=128)


class LockTimeoutIn(BaseModel):
    minutes: int = Field(ge=0, le=1440)
