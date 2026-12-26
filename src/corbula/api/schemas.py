"""Pydantic request/response schemas for the local HTTP API."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ..services.settings_service import MAX_STORAGE_LIMIT_BYTES

PreferredPlayerLiteral = Literal["builtin", "vlc", "frame", "mpv", "iina"]
ExternalPlayerLiteral = Literal["vlc", "frame", "mpv", "iina"]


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


class FolderStatOut(BaseModel):
    folder_id: int
    count: int
    bytes: int


class FolderStatsOut(BaseModel):
    folders: list[FolderStatOut]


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
    encrypted: bool = False
    has_passphrase: bool = False
    last_error: str | None = None
    syncing: bool = False
    auto_gc_supported: bool = False
    auto_gc_enabled: bool = True
    managed_chat_id: int | None = None


class SyncEncryptionIn(BaseModel):
    passphrase: str = Field(min_length=8, max_length=256)
    push_snapshot: bool = True


class SyncEpochResetOut(BaseModel):
    ok: bool
    epoch: int = 0
    detail: str | None = None


class SyncPruneSegmentOut(BaseModel):
    message_id: int
    file_name: str


class SyncPrunePlanOut(BaseModel):
    chat_id: int | None = None  # None = Saved Messages
    checkpoint: SyncPruneSegmentOut
    prunable: list[SyncPruneSegmentOut]
    total_segments: int
    prunable_count: int
    encrypted: bool


class SyncSettingsIn(BaseModel):
    enabled: bool | None = None
    device_name: str | None = Field(default=None, max_length=64)
    chat_id: int | None = None  # 0 / null = Saved Messages
    warn_threshold: int | None = Field(default=None, ge=0)
    auto_gc: bool | None = None
    auto_create_channel: bool = False


class SyncAutoChannelOut(BaseModel):
    chat_id: int
    title: str
    created: bool
    hidden: bool


class SyncPullOut(BaseModel):
    ok: bool
    applied: int = 0
    segments: int = 0
    epoch: int = 0
    changed: bool = False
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
    name: str = Field(min_length=1, max_length=255)
    icon: str | None = Field(default=None, max_length=64)
    sort_order: int = 0
    upload_chat_id: int | None = None
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")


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


class BulkItemRefIn(BaseModel):
    chat_id: int
    message_id: int


class BulkFolderItemsIn(BaseModel):
    folder_id: int
    items: list[BulkItemRefIn] = Field(min_length=1, max_length=2000)


class BulkMoveItemsIn(BaseModel):
    source_folder_id: int
    target_folder_id: int
    items: list[BulkItemRefIn] = Field(min_length=1, max_length=2000)


class BulkFolderItemsOut(BaseModel):
    folder_id: int
    affected: list[BulkItemRefIn]
    count: int


class BulkMoveItemsOut(BaseModel):
    source_folder_id: int
    target_folder_id: int
    linked: list[BulkItemRefIn]
    unlinked: list[BulkItemRefIn]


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
    tags: list[str] = []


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
    token: str = Field(min_length=1, max_length=128)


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


class ExternalPlayerIn(BaseModel):
    player: ExternalPlayerLiteral


class ExternalPlayersOut(BaseModel):
    vlc: bool
    frame: bool
    mpv: bool = False
    iina: bool = False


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


class TransferOut(BaseModel):
    id: str
    direction: Literal["download", "upload"]
    source: Literal["gui", "mount"]
    name: str
    status: str
    transferred: int
    total: int
    speed_bps: int = 0
    error: str | None = None
    dest_path: str | None = None
    folder_id: int | None = None
    chat_id: int | None = None
    message_id: int | None = None


class TransferListOut(BaseModel):
    items: list[TransferOut]
    active_count: int
    mount_uploads_active: int


class TransferClearOut(BaseModel):
    removed: int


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


class PreferredPlayerIn(BaseModel):
    player: PreferredPlayerLiteral


class PreferredPlayerOut(BaseModel):
    player: PreferredPlayerLiteral
    available: ExternalPlayersOut


class AutoMountIn(BaseModel):
    enabled: bool


class AutoMountOut(BaseModel):
    enabled: bool


class FfmpegHealthOut(BaseModel):
    available: bool
    ffmpeg_available: bool
    ffprobe_available: bool
    version: str | None = None


class PlayersHealthOut(BaseModel):
    preferred: PreferredPlayerLiteral
    available: ExternalPlayersOut
    detected: list[str]


class MountHealthOut(BaseModel):
    available: bool
    backend: str
    mounted: bool
    mountpoint: str | None = None
    default_mountpoint: str
    auto_mount: bool
    hint: str | None = None


class FloodGateHealthOut(BaseModel):
    active: bool
    wait_seconds: float


class ThumbnailCacheHealthOut(BaseModel):
    files: int
    bytes: int
    max_bytes: int


class LogHealthOut(BaseModel):
    path: str
    exists: bool
    bytes: int
    total_bytes: int
    files: int
    level: str


class DatabaseHealthOut(BaseModel):
    bytes: int


class SystemHealthOut(BaseModel):
    version: str
    python_version: str
    platform: str
    cryptg_available: bool
    ffmpeg: FfmpegHealthOut
    players: PlayersHealthOut
    mount: MountHealthOut
    flood_gate: FloodGateHealthOut
    thumbnail_cache: ThumbnailCacheHealthOut
    logs: LogHealthOut
    database: DatabaseHealthOut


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


class TagCountOut(BaseModel):
    tag: str
    count: int


class TagsOverviewOut(BaseModel):
    tags: list[TagCountOut]
    by_item: dict[str, list[str]]


class BulkTagIn(BaseModel):
    items: list[BulkItemRefIn] = Field(min_length=1, max_length=2000)
    tags: list[str] = Field(min_length=1, max_length=32)


class BulkTagOut(BaseModel):
    affected: int


class SmartViewIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    query: str = Field(default="", max_length=256)
    kind: Literal["image", "video", "audio", "doc"] | None = None
    min_size: int | None = Field(default=None, ge=0)
    max_size: int | None = Field(default=None, ge=0)
    tags: list[str] = Field(default_factory=list, max_length=32)
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")


class SmartViewUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    query: str | None = Field(default=None, max_length=256)
    kind: Literal["image", "video", "audio", "doc"] | None = None
    min_size: int | None = Field(default=None, ge=0)
    max_size: int | None = Field(default=None, ge=0)
    tags: list[str] | None = Field(default=None, max_length=32)
    color: str | None = Field(default=None, pattern="^#[0-9a-fA-F]{6}$")


class SmartViewOut(BaseModel):
    id: int
    name: str
    query: str
    kind: str | None = None
    min_size: int | None = None
    max_size: int | None = None
    tags: list[str] = []
    sort_order: int = 0
    color: str | None = None


class UpdateCheckIn(BaseModel):
    force: bool = False


class UpdateStatusOut(BaseModel):
    state: str
    current_version: str
    install_kind: str
    can_auto_update: bool
    can_auto_update_reason: str
    update_available: bool = False
    latest_version: str | None = None
    release_url: str
    release_notes: str = ""
    asset_name: str | None = None
    asset_size: int | None = None
    has_checksum: bool = False
    downloaded_bytes: int = 0
    total_bytes: int = 0
    error: str | None = None
    checked_at_iso: str | None = None


class UpdateOpenReleaseOut(BaseModel):
    opened: bool
    url: str
