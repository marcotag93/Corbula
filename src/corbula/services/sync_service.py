"""Cross-machine structure sync engine.

Ties the op-log primitives (:mod:`sync_log`) to the Telegram transport. The
write-ahead log lives as a sequence of small JSON documents (optionally gzip-
compressed and AES-256-GCM encrypted, ``v1``-``v4``) uploaded into a dedicated
private owned broadcast channel (auto-created ``Corbula Sync`` by default),
any other owned channel, or **Saved Messages**. Each push appends one *segment*
(a batch of local ops, or a full snapshot for compaction / epoch reset); each
pull reads segments newer than a stored high-watermark, merges them
last-writer-wins, and advances the watermark.

On owned broadcast channels with Auto-GC enabled, periodic compaction publishes
SHA-256-verified checkpoints and garbage-collects superseded ``.corbula-sync-*``
segments after a grace window. Saved Messages remains strictly append-only.
``reset_epoch_and_push`` bumps an **epoch** and publishes a fresh snapshot so
peers adopt the new generation cleanly.

This module performs Telegram I/O only through :class:`TelegramReader` (read)
and :class:`TelegramWriter` (scoped write) — never Telethon directly.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import secrets
import socket
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, TypeGuard

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import MAX_SYNC_PASSPHRASE_LEN, MIN_SYNC_PASSPHRASE_LEN, SyncPassphraseStore
from ..db.repositories import SettingRepo, SyncOpRepo, SyncTombstoneRepo
from ..db.session import Database, get_database
from ..telegram.readers import (
    SYNC_FILE_PREFIX,
    ChatNotAllowedError,
    DocumentTooLargeError,
    SyncSegment,
    TelegramReader,
)
from ..telegram.uploader import GC_BATCH_LIMIT, SyncDeleteNotAllowedError, TelegramWriter
from . import revision, sync_clock, sync_crypto, sync_log
from .settings_service import KEY_HIDDEN_CHANNELS, SettingsService
from .sync_crypto import (
    SEGMENT_VERSION_V2,
    SEGMENT_VERSION_V3_ENC,
    SEGMENT_VERSION_V3_PLAIN,
    SyncDecryptionError,
    SyncEncryptionKeyMissingError,
    SyncEnvelopeError,
)
from .sync_worker import SyncWorker

logger = logging.getLogger(__name__)

SEGMENT_VERSION = 1
_SUPPORTED_VERSIONS = (
    SEGMENT_VERSION,
    SEGMENT_VERSION_V2,
    SEGMENT_VERSION_V3_PLAIN,
    SEGMENT_VERSION_V3_ENC,
)
_ENCRYPTED_VERSIONS = (SEGMENT_VERSION_V2, SEGMENT_VERSION_V3_ENC)
KIND_OPS = "ops"
KIND_SNAPSHOT = "snapshot"
COMPACT_EVERY = 20
_SNAPSHOT_EVERY = COMPACT_EVERY
MAX_INTERMEDIATE_DELTAS = 4 * COMPACT_EVERY
GC_GRACE_SECONDS = 900
GC_MAX_BATCHES_PER_RUN = 10
_COMPRESS_MIN_BYTES = 2048
_MAX_VERIFIED_SNAPSHOTS = 8
_MIN_BACKUP_CHECKPOINTS = 2
_SHA256_HEX_LEN = 64
_GC_COMPACT_DELAY = 0.5
_GC_NEXT_BATCH_DELAY = 3.0
_GC_BURST_COOLDOWN_SECONDS = 60.0
_GC_GRACE_JITTER_MIN = 5.0
_GC_GRACE_JITTER_MAX = 20.0
_EPOCH_PEEK_TAIL = 5
_SEGMENT_COUNT_KEY = "sync_segment_count"
# Default segment count past which the UI nudges the user to prune the
# append-only WAL. User-configurable in Settings; 0 disables the nudge.
DEFAULT_SEGMENT_WARN_THRESHOLD = 100
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_SYNC_EPOCH_NAME_RE = re.compile(r"^\.corbula-sync-e(\d{6,})-(?:snap-)?[0-9a-f]{8}\.json\Z")
_UNSET: Any = object()
_MAX_UID_LEN = 32
_MAX_ICON_LEN = 64
_MAX_DEVICE_LEN = 64
_MAX_REF_LEN = 128
_MAX_NAME_LEN = 255
_ITEM_REF_PARTS = 3
_MAX_SETTING_ITEMS = 2000
_MAX_SETTING_KEY_STR_LEN = 32
_MAX_SMART_VIEW_NAME_LEN = 128
_MAX_SMART_VIEW_QUERY_LEN = 256
_MAX_SMART_VIEW_TAGS = 32


class _SegmentValidationError(ValueError):
    """Raised internally when a remote sync segment fails schema validation."""


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any, max_len: int) -> TypeGuard[str]:
    return isinstance(value, str) and 1 <= len(value) <= max_len


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise _SegmentValidationError(reason)


def _validate_upsert_op(op: dict[str, Any]) -> None:
    _require(_is_nonempty_str(op.get("uid"), _MAX_UID_LEN), "invalid folder uid")
    parent_uid = op.get("parent_uid")
    _require(parent_uid is None or _is_nonempty_str(parent_uid, _MAX_UID_LEN), "invalid parent_uid")
    _require(_is_nonempty_str(op.get("name"), _MAX_NAME_LEN), "invalid folder name")
    _require(_is_int(op.get("sort_order", 0)), "invalid sort_order")
    icon = op.get("icon")
    _require(icon is None or (isinstance(icon, str) and len(icon) <= _MAX_ICON_LEN), "invalid icon")
    color = op.get("color")
    _require(
        color is None or (isinstance(color, str) and bool(_COLOR_RE.fullmatch(color))),
        "invalid color",
    )
    upload_chat_id = op.get("upload_chat_id")
    _require(upload_chat_id is None or _is_int(upload_chat_id), "invalid upload_chat_id")


def _validate_setting_op(op: dict[str, Any]) -> None:
    key = op.get("key")
    _require(
        isinstance(key, str) and key in sync_log.SYNCED_SETTING_KEYS,
        f"invalid setting key {key!r}",
    )
    value = op.get("value")
    if key in ("hidden_channels", "channel_order"):
        if not isinstance(value, list) or len(value) > _MAX_SETTING_ITEMS:
            raise _SegmentValidationError(f"invalid {key} value")
        for item in value:
            _require(_is_int(item), f"invalid {key} chat_id")
        return
    if not isinstance(value, dict) or len(value) > _MAX_SETTING_ITEMS:
        raise _SegmentValidationError("invalid channel_colors value")
    for k, v in value.items():
        _require(_is_nonempty_str(k, _MAX_SETTING_KEY_STR_LEN), "invalid channel_colors key")
        _require(k == k.strip(), "invalid channel_colors key")
        try:
            int(k)
        except ValueError as exc:
            raise _SegmentValidationError("invalid channel_colors key") from exc
        _require(isinstance(v, str) and bool(_COLOR_RE.fullmatch(v)), "invalid channel color")


def _validate_tag_value(tag: Any) -> None:
    _require(isinstance(tag, str), "invalid tag")
    try:
        normalized = sync_log.normalize_tag(tag)
    except ValueError as exc:
        raise _SegmentValidationError("invalid tag") from exc
    _require(normalized == tag, "non-canonical tag")


def _validate_smart_view_op(op: dict[str, Any]) -> None:
    _require(_is_nonempty_str(op.get("uid"), _MAX_UID_LEN), "invalid smart_view uid")
    name = op.get("name")
    _require(
        _is_nonempty_str(name, _MAX_SMART_VIEW_NAME_LEN) and bool(name.strip()),
        "invalid smart_view name",
    )
    query = op.get("query", "")
    _require(isinstance(query, str) and len(query) <= _MAX_SMART_VIEW_QUERY_LEN, "invalid query")
    kind = op.get("kind")
    _require(kind is None or kind in sync_log.SMART_VIEW_KINDS, "invalid smart_view kind")
    min_size = op.get("min_size")
    max_size = op.get("max_size")
    _require(min_size is None or (_is_int(min_size) and min_size >= 0), "invalid min_size")
    _require(max_size is None or (_is_int(max_size) and max_size >= 0), "invalid max_size")
    _require(
        min_size is None or max_size is None or min_size <= max_size,
        "min_size exceeds max_size",
    )
    tags = op.get("tags", [])
    _require(isinstance(tags, list) and len(tags) <= _MAX_SMART_VIEW_TAGS, "invalid tags")
    for tag in tags:
        _validate_tag_value(tag)
    _require(_is_int(op.get("sort_order", 0)), "invalid smart_view sort_order")
    color = op.get("color")
    _require(
        color is None or (isinstance(color, str) and bool(_COLOR_RE.fullmatch(color))),
        "invalid smart_view color",
    )


def _validate_op(op: Any) -> None:
    _require(isinstance(op, dict), "op is not an object")
    op_type = op.get("t")
    _require(
        op_type
        in (
            sync_log.OP_UPSERT_FOLDER,
            sync_log.OP_DELETE_FOLDER,
            sync_log.OP_LINK_ITEM,
            sync_log.OP_UNLINK_ITEM,
            sync_log.OP_UPSERT_SETTING,
            sync_log.OP_ADD_TAG,
            sync_log.OP_REMOVE_TAG,
            sync_log.OP_UPSERT_SMART_VIEW,
            sync_log.OP_DELETE_SMART_VIEW,
        ),
        f"unknown op type {op_type!r}",
    )
    _require(sync_clock.is_valid_hlc(op.get("hlc")), "invalid op hlc")
    if op_type == sync_log.OP_UPSERT_FOLDER:
        _validate_upsert_op(op)
    elif op_type == sync_log.OP_DELETE_FOLDER:
        _require(_is_nonempty_str(op.get("uid"), _MAX_UID_LEN), "invalid delete uid")
    elif op_type == sync_log.OP_UPSERT_SETTING:
        _validate_setting_op(op)
    elif op_type in (sync_log.OP_ADD_TAG, sync_log.OP_REMOVE_TAG):
        _require(
            _is_int(op.get("chat_id")) and _is_int(op.get("message_id")),
            "invalid tag chat_id/message_id",
        )
        _validate_tag_value(op.get("tag"))
    elif op_type == sync_log.OP_UPSERT_SMART_VIEW:
        _validate_smart_view_op(op)
    elif op_type == sync_log.OP_DELETE_SMART_VIEW:
        _require(_is_nonempty_str(op.get("uid"), _MAX_UID_LEN), "invalid smart_view delete uid")
    else:
        _require(_is_nonempty_str(op.get("folder_uid"), _MAX_UID_LEN), "invalid item folder_uid")
        _require(
            _is_int(op.get("chat_id")) and _is_int(op.get("message_id")),
            "invalid item chat_id/message_id",
        )


def _validate_tombstone(entry: Any) -> None:
    _require(isinstance(entry, dict), "tombstone is not an object")
    kind = entry.get("kind")
    ref = entry.get("ref")
    _require(kind in ("folder", "item", "tag", "smart_view"), f"invalid tombstone kind {kind!r}")
    _require(_is_nonempty_str(ref, _MAX_REF_LEN), "invalid tombstone ref")
    _require(sync_clock.is_valid_hlc(entry.get("hlc")), "invalid tombstone hlc")
    if kind in ("folder", "smart_view"):
        _require(len(ref) <= _MAX_UID_LEN, f"invalid {kind} tombstone ref")
        return
    parts = ref.split(":")
    if kind == "tag":
        _require(len(parts) == _ITEM_REF_PARTS, "invalid tag tombstone ref")
        for part in parts[:2]:
            _require(part == part.strip(), "invalid tag tombstone id")
            try:
                int(part)
            except ValueError as exc:
                raise _SegmentValidationError("invalid tag tombstone id") from exc
        _validate_tag_value(parts[2])
        return
    _require(
        len(parts) == _ITEM_REF_PARTS and _is_nonempty_str(parts[0], _MAX_UID_LEN),
        "invalid item tombstone ref",
    )
    for part in parts[1:]:
        _require(part == part.strip(), "invalid item tombstone id")
        try:
            int(part)
        except ValueError as exc:
            raise _SegmentValidationError("invalid item tombstone id") from exc


def _validate_segment_body(payload: dict[str, Any]) -> None:
    epoch = payload.get("epoch")
    if not isinstance(epoch, int) or isinstance(epoch, bool) or epoch < 0:
        raise _SegmentValidationError("invalid epoch")
    kind = payload.get("kind")
    _require(kind in (KIND_OPS, KIND_SNAPSHOT), f"invalid kind {kind!r}")
    ops = payload.get("ops")
    if not isinstance(ops, list):
        raise _SegmentValidationError("ops is not a list")
    for op in ops:
        _validate_op(op)
    tombstones = payload.get("tombstones")
    if tombstones is not None:
        if not isinstance(tombstones, list):
            raise _SegmentValidationError("tombstones is not a list")
        for entry in tombstones:
            _validate_tombstone(entry)
    compacted_up_to = payload.get("compacted_up_to_msg_id")
    if compacted_up_to is not None:
        _require(
            _is_int(compacted_up_to) and compacted_up_to >= 0,
            "invalid compacted_up_to_msg_id",
        )


def _segment_epoch_from_name(file_name: str) -> int | None:
    match = _SYNC_EPOCH_NAME_RE.fullmatch(file_name)
    return int(match.group(1)) if match is not None else None


def _effective_compacted_up_to(payload: dict[str, Any], seg_msg_id: int) -> int | None:
    raw = payload.get("compacted_up_to_msg_id")
    if not _is_int(raw) or seg_msg_id <= 0:
        return None
    return min(raw, seg_msg_id - 1)


@dataclass(slots=True, frozen=True)
class _UploadedSnapshot:
    message_id: int
    file_name: str
    sha256: str
    epoch: int
    compacted_up_to_msg_id: int


@dataclass(slots=True, frozen=True)
class _VerifiedSnapshot:
    msg_id: int
    epoch: int
    compacted_up_to_msg_id: int
    sha256: str
    draining: bool = False


def _serialize_verified_snapshots(entries: Sequence[_VerifiedSnapshot]) -> str:
    by_id: dict[int, _VerifiedSnapshot] = {entry.msg_id: entry for entry in entries}
    ordered = sorted(by_id.values(), key=lambda e: e.msg_id)[-_MAX_VERIFIED_SNAPSHOTS:]
    raw: list[dict[str, Any]] = []
    for entry in ordered:
        item: dict[str, Any] = {
            "msg_id": entry.msg_id,
            "epoch": entry.epoch,
            "compacted_up_to_msg_id": entry.compacted_up_to_msg_id,
            "sha256": entry.sha256,
        }
        if entry.draining:
            item["draining"] = True
        raw.append(item)
    return json.dumps(raw, separators=(",", ":"))


def _parse_verified_snapshots(raw: str | None) -> list[_VerifiedSnapshot]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[_VerifiedSnapshot] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        msg_id = item.get("msg_id")
        epoch = item.get("epoch")
        compacted = item.get("compacted_up_to_msg_id")
        sha256 = item.get("sha256")
        draining = item.get("draining", False)
        if (
            _is_int(msg_id)
            and msg_id > 0
            and _is_int(epoch)
            and epoch >= 0
            and _is_int(compacted)
            and compacted >= 0
            and isinstance(sha256, str)
            and len(sha256) == _SHA256_HEX_LEN
            and isinstance(draining, bool)
        ):
            out.append(
                _VerifiedSnapshot(
                    msg_id=msg_id,
                    epoch=epoch,
                    compacted_up_to_msg_id=compacted,
                    sha256=sha256,
                    draining=draining,
                )
            )
    out.sort(key=lambda e: e.msg_id)
    return out[-_MAX_VERIFIED_SNAPSHOTS:]


@dataclass(slots=True, frozen=True)
class SyncStatus:
    enabled: bool
    device_id: str
    device_name: str
    epoch: int
    high_watermark: int
    pending_ops: int
    last_synced_at: str | None
    chat_id: int | None  # None = Saved Messages
    warn_threshold: int
    encrypted: bool = False
    has_passphrase: bool = False
    last_error: str | None = None
    syncing: bool = False
    auto_gc_supported: bool = False
    auto_gc_enabled: bool = True
    managed_chat_id: int | None = None


@dataclass(slots=True, frozen=True)
class PruneSegment:
    message_id: int
    file_name: str


@dataclass(slots=True, frozen=True)
class PrunePlan:
    chat_id: int | None  # None = Saved Messages
    checkpoint: PruneSegment
    prunable: list[PruneSegment]
    total_segments: int
    prunable_count: int
    encrypted: bool


@dataclass(slots=True, frozen=True)
class PullResult:
    applied: int
    segments: int
    epoch: int
    changed: bool = False


@dataclass(slots=True, frozen=True)
class PushResult:
    pushed_ops: int
    segment_uploaded: bool


@dataclass(slots=True, frozen=True)
class SegmentCount:
    count: int
    threshold: int
    over: bool
    chat_id: int | None  # None = Saved Messages


class SyncService:
    def __init__(
        self,
        db: Database | None = None,
        reader: TelegramReader | None = None,
        writer: TelegramWriter | None = None,
        is_locked: Callable[[], Awaitable[bool]] | None = None,
        passphrase_store: Any | None = None,
        settings_service: SettingsService | None = None,
    ) -> None:
        self._db = db or get_database()
        self._reader = reader or TelegramReader()
        self._writer = writer or TelegramWriter(reader=self._reader)
        self._passphrase_store = passphrase_store or SyncPassphraseStore
        self._settings_service = settings_service
        self._lock = asyncio.Lock()
        self._last_error: str | None = None
        self._gc_consecutive_batches = 0
        self._worker = SyncWorker(
            push=self.push,
            is_enabled=self.is_enabled,
            is_locked=is_locked,
            flood_wait_remaining=getattr(self._reader, "flood_wait_remaining", None),
            gc_sweep=self.run_gc_sweep,
        )

    @property
    def _push_handle(self) -> asyncio.TimerHandle | None:
        return self._worker.pending_timer

    @property
    def _gc_handle(self) -> asyncio.TimerHandle | None:
        return self._worker.pending_gc_timer

    def _now_utc(self) -> datetime:
        return datetime.now(UTC)

    # ----- settings helpers ------------------------------------------------ #

    async def _get_int(self, settings: SettingRepo, key: str, default: int = 0) -> int:
        raw = await settings.get(key)
        return int(raw) if raw is not None else default

    async def is_enabled(self) -> bool:
        async with self._db.session() as session:
            return (await SettingRepo(session).get(sync_log.ENABLED_KEY)) == "1"

    async def _chat_id_setting(self, settings: SettingRepo) -> int | None:
        raw = await settings.get(sync_log.CHAT_ID_KEY)
        return int(raw) if raw else None

    async def _managed_chat_id_setting(self, settings: SettingRepo) -> int | None:
        raw = await settings.get(sync_log.MANAGED_CHAT_ID_KEY)
        return int(raw) if raw else None

    async def _warn_threshold(self, settings: SettingRepo) -> int:
        return await self._get_int(
            settings, sync_log.WARN_THRESHOLD_KEY, DEFAULT_SEGMENT_WARN_THRESHOLD
        )

    async def _is_owned_broadcast(self, chat_id: int) -> bool:
        checker = getattr(self._reader, "is_owned_broadcast_channel", None)
        if not callable(checker):
            return False
        return bool(await checker(chat_id))

    async def _is_auto_gc_active_for_chat(self, chat_id: int) -> bool:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            configured = await self._chat_id_setting(settings)
            auto_gc_enabled = (await settings.get(sync_log.AUTO_GC_KEY)) != "0"
            cached_raw = await settings.get(sync_log.AUTO_GC_SUPPORTED_KEY)
        if configured is None or configured != chat_id or not auto_gc_enabled:
            return False
        supported = await self._is_owned_broadcast(chat_id)
        desired = "1" if supported else "0"
        if cached_raw != desired:
            async with self._db.write_session() as session:
                await SettingRepo(session).set(sync_log.AUTO_GC_SUPPORTED_KEY, desired)
        return supported

    async def _find_or_create_sync_channel_locked(self) -> tuple[int, bool, int | None]:
        async with self._db.session() as session:
            prev_managed = await self._managed_chat_id_setting(SettingRepo(session))
        if prev_managed is not None and await self._is_owned_broadcast(prev_managed):
            return prev_managed, False, prev_managed
        finder = getattr(self._reader, "find_managed_sync_channel", None)
        found = await finder() if callable(finder) else None
        if found is not None:
            chat_id = int(found)
            created = False
        else:
            chat_id = int(await self._writer.create_sync_channel())
            created = True
        async with self._db.write_session() as session:
            await SettingRepo(session).set(sync_log.MANAGED_CHAT_ID_KEY, str(chat_id))
        return chat_id, created, prev_managed

    async def _apply_default_hide_locked(
        self, chat_id: int, *, created: bool, prev_managed: int | None
    ) -> None:
        if created:
            settings_svc = self._settings_service or SettingsService(db=self._db)
            await settings_svc.set_channel_hidden(chat_id, True)
            return
        if prev_managed == chat_id:
            return
        # First attach on a 2nd PC: hide locally without minting an HLC or WAL
        # op so the subsequent pull adopts the 1st PC's full hidden_channels list.
        async with self._db.write_session() as session:
            repo = SettingRepo(session)
            current = set(
                sync_log._parse_synced_setting(
                    KEY_HIDDEN_CHANNELS, await repo.get(KEY_HIDDEN_CHANNELS)
                )
            )
            if chat_id not in current:
                current.add(chat_id)
                await repo.set(KEY_HIDDEN_CHANNELS, json.dumps(sorted(current)))

    async def _ensure_sync_channel_locked(
        self, *, hide_by_default: bool = True
    ) -> tuple[int, bool]:
        chat_id, created, prev_managed = await self._find_or_create_sync_channel_locked()
        if hide_by_default:
            await self._apply_default_hide_locked(
                chat_id, created=created, prev_managed=prev_managed
            )
        return chat_id, created

    async def ensure_sync_channel(self, *, hide_by_default: bool = True) -> tuple[int, bool]:
        """Find or idempotently create the private ``Corbula Sync`` channel."""
        async with self._lock:
            return await self._ensure_sync_channel_locked(hide_by_default=hide_by_default)

    async def _resolve_auto_gc_support(
        self,
        *,
        target_after: int | None,
        chat_changed: bool,
        effective_enabled: bool,
        was_enabled: bool,
        cached_supported: str | None,
    ) -> bool | None:
        if target_after is None:
            return False
        needs_probe = chat_changed or (
            effective_enabled and (not was_enabled or cached_supported is None)
        )
        if not needs_probe:
            return None
        try:
            return await self._is_owned_broadcast(target_after)
        except Exception:
            if chat_changed:
                raise
            logger.debug("sync: skipped broadcast check while updating settings", exc_info=True)
            return None

    async def _persist_settings_locked(
        self,
        *,
        enabled: bool | None,
        device_name: str | None,
        warn_threshold: int | None,
        auto_gc: bool | None,
        auto_gc_supported: bool | None,
        chat_changed: bool,
        new_chat: int | None,
    ) -> None:
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            if enabled is not None:
                await settings.set(sync_log.ENABLED_KEY, "1" if enabled else "0")
            if device_name is not None:
                await settings.set(sync_log.DEVICE_NAME_KEY, device_name.strip()[:64])
            if warn_threshold is not None:
                await settings.set(sync_log.WARN_THRESHOLD_KEY, str(max(0, warn_threshold)))
            if auto_gc is not None:
                await settings.set(sync_log.AUTO_GC_KEY, "1" if auto_gc else "0")
            if auto_gc_supported is not None:
                await settings.set(
                    sync_log.AUTO_GC_SUPPORTED_KEY, "1" if auto_gc_supported else "0"
                )
            if chat_changed:
                if new_chat is None:
                    await settings.delete(sync_log.CHAT_ID_KEY)
                else:
                    await settings.set(sync_log.CHAT_ID_KEY, str(new_chat))
                # A different chat is a fresh log: reset watermarks and GC state.
                await settings.set(sync_log.HWM_KEY, "0")
                await settings.set(_SEGMENT_COUNT_KEY, "0")
                await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
                await settings.delete(sync_log.PENDING_GC_KEY)
                await settings.delete(sync_log.PENDING_COMPACT_KEY)
                await settings.delete(sync_log.GC_MIGRATED_KEY)
                self._gc_consecutive_batches = 0

    async def _normalize_and_validate_chat_locked(self, raw_chat: int | None) -> int | None:
        if raw_chat is None:
            return None
        saved_info = await self._reader.get_saved_messages()
        if saved_info is not None and raw_chat == saved_info.chat_id:
            return None
        if not await self._reader.is_allowed_chat(raw_chat):
            raise ChatNotAllowedError("Sync channel must be an owned channel or Saved Messages")
        return raw_chat

    async def set_settings(
        self,
        *,
        enabled: bool | None = None,
        device_name: str | None = None,
        chat_id: int | None = _UNSET,
        warn_threshold: int | None = None,
        auto_gc: bool | None = None,
        auto_create_channel: bool = False,
    ) -> tuple[SyncStatus, bool]:
        """Persist sync settings. Returns ``(status, needs_snapshot)`` — a fresh
        snapshot is wanted when sync becomes (or stays) enabled and the target
        chat just changed, so the new chat starts self-contained.

        Passing ``chat_id=0`` or ``chat_id=None`` switches to Saved Messages;
        omitting ``chat_id`` leaves the configured channel unchanged.
        """
        update_chat = chat_id is not _UNSET
        raw_new_chat = (chat_id or None) if update_chat else None

        async with self._lock:
            async with self._db.session() as session:
                settings = SettingRepo(session)
                was_enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
                prev_chat = await self._chat_id_setting(settings)
                cached_supported = await settings.get(sync_log.AUTO_GC_SUPPORTED_KEY)

            effective_enabled = was_enabled if enabled is None else bool(enabled)
            if (
                update_chat
                and raw_new_chat is not None
                and (effective_enabled or raw_new_chat != prev_chat)
            ):
                raw_new_chat = await self._normalize_and_validate_chat_locked(raw_new_chat)
            explicit_custom = update_chat and raw_new_chat is not None
            auto_created: tuple[int, bool, int | None] | None = None
            auto_gc_supported: bool | None = None

            if effective_enabled and auto_create_channel and not explicit_custom:
                auto_created = await self._find_or_create_sync_channel_locked()
                new_chat: int | None = auto_created[0]
                should_update_chat = True
                auto_gc_supported = True
            else:
                new_chat = raw_new_chat
                should_update_chat = update_chat

            chat_changed = should_update_chat and new_chat != prev_chat
            target_after = new_chat if should_update_chat else prev_chat
            if auto_gc_supported is None:
                auto_gc_supported = await self._resolve_auto_gc_support(
                    target_after=target_after,
                    chat_changed=chat_changed,
                    effective_enabled=effective_enabled,
                    was_enabled=was_enabled,
                    cached_supported=cached_supported,
                )

            if chat_changed and was_enabled:
                try:
                    await self._pull_locked(trigger_gc=False)
                except Exception:
                    logger.warning(
                        "sync: best-effort pull from previous channel failed before switching",
                        exc_info=True,
                    )

            await self._persist_settings_locked(
                enabled=enabled,
                device_name=device_name,
                warn_threshold=warn_threshold,
                auto_gc=auto_gc,
                auto_gc_supported=auto_gc_supported,
                chat_changed=chat_changed,
                new_chat=new_chat,
            )

            if auto_created is not None:
                await self._apply_default_hide_locked(
                    auto_created[0], created=auto_created[1], prev_managed=auto_created[2]
                )

        status = await self.status()
        if not status.enabled:
            await self.cancel_scheduled()
        elif auto_gc is False or chat_changed or not status.auto_gc_supported:
            await self._worker.cancel_gc()
        elif auto_gc is True and status.auto_gc_supported and status.chat_id is not None:
            await self._schedule_post_activity_compaction(
                status.chat_id, allow_inline_snapshot=False
            )
        newly_enabled = bool(enabled) and not was_enabled
        needs_snapshot = status.enabled and (chat_changed or newly_enabled)
        return status, needs_snapshot

    async def status(self) -> SyncStatus:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            name = await settings.get(sync_log.DEVICE_NAME_KEY) or socket.gethostname() or device_id
            pending = await sync_log.count_pending_ops(session)
            encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
            chat_id = await self._chat_id_setting(settings)
            auto_gc_supported = (
                chat_id is not None and (await settings.get(sync_log.AUTO_GC_SUPPORTED_KEY)) == "1"
            )
            auto_gc_enabled = (await settings.get(sync_log.AUTO_GC_KEY)) != "0"
            managed_chat_id = await self._managed_chat_id_setting(settings)
            return SyncStatus(
                enabled=(await settings.get(sync_log.ENABLED_KEY)) == "1",
                device_id=device_id,
                device_name=name,
                epoch=await self._get_int(settings, sync_log.EPOCH_KEY),
                high_watermark=await self._get_int(settings, sync_log.HWM_KEY),
                pending_ops=pending,
                last_synced_at=await settings.get(sync_log.LAST_AT_KEY),
                chat_id=chat_id,
                warn_threshold=await self._warn_threshold(settings),
                encrypted=encrypted,
                has_passphrase=bool(self._load_passphrase()),
                last_error=self._worker.last_error or self._last_error,
                syncing=self._lock.locked() or self._worker.is_running,
                auto_gc_supported=auto_gc_supported,
                auto_gc_enabled=auto_gc_enabled,
                managed_chat_id=managed_chat_id,
            )

    def _load_passphrase(self) -> str | None:
        return self._passphrase_store.load()

    async def _store_encryption_creds(
        self, passphrase: str, *, clear_verified: bool = True
    ) -> None:
        self._passphrase_store.store(passphrase)
        salt = sync_crypto.generate_salt()
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            await settings.set(sync_log.ENCRYPTED_KEY, "1")
            await settings.set(sync_log.KDF_SALT_KEY, salt.hex())
            if clear_verified:
                await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
        sync_crypto.clear_key_cache()

    async def _restore_encryption_creds(
        self,
        *,
        was_encrypted: bool,
        prev_salt: str | None,
        prev_passphrase: str | None,
        prev_verified: str | None,
    ) -> None:
        if prev_passphrase is not None:
            self._passphrase_store.store(prev_passphrase)
        else:
            self._passphrase_store.clear()
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            if was_encrypted:
                await settings.set(sync_log.ENCRYPTED_KEY, "1")
            else:
                await settings.delete(sync_log.ENCRYPTED_KEY)
            if prev_salt is not None:
                await settings.set(sync_log.KDF_SALT_KEY, prev_salt)
            else:
                await settings.delete(sync_log.KDF_SALT_KEY)
            if prev_verified is not None:
                await settings.set(sync_log.VERIFIED_SNAPSHOTS_KEY, prev_verified)
            else:
                await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
        sync_crypto.clear_key_cache()

    async def set_encryption(self, passphrase: str) -> SyncStatus:
        """Store ``passphrase`` in the OS keyring and enable AEAD sync."""
        prev_passphrase = self._load_passphrase()
        self._passphrase_store.store(passphrase)
        salt = sync_crypto.generate_salt()
        async with self._lock, self._db.write_session() as session:
            settings = SettingRepo(session)
            was_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
            await settings.set(sync_log.ENCRYPTED_KEY, "1")
            await settings.set(sync_log.KDF_SALT_KEY, salt.hex())
            if not was_encrypted or (prev_passphrase and prev_passphrase != passphrase.strip()):
                await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
        sync_crypto.clear_key_cache()
        self._last_error = None
        self._worker.clear_error()
        return await self.status()

    async def _verify_encryption_transition_locked(
        self,
        *,
        cleaned: str,
        was_encrypted: bool,
        prev_salt: str | None,
        prev_passphrase: str | None,
        prev_verified: str | None,
    ) -> None:
        async def _abort(exc: Exception, *, rollback: bool) -> None:
            if rollback:
                await self._restore_encryption_creds(
                    was_encrypted=was_encrypted,
                    prev_salt=prev_salt,
                    prev_passphrase=prev_passphrase,
                    prev_verified=prev_verified,
                )
            self._last_error = str(exc)
            await self._worker.cancel(clear_error=False)

        if not was_encrypted or prev_passphrase:
            try:
                await self._pull_locked(trigger_gc=False)
            except SyncDecryptionError:
                await self._store_encryption_creds(cleaned, clear_verified=True)
                try:
                    await self._pull_locked(trigger_gc=False)
                except Exception as exc:
                    await _abort(exc, rollback=True)
                    raise
            except Exception as exc:
                await _abort(exc, rollback=False)
                raise
            else:
                key_changed = (not was_encrypted) or (cleaned != prev_passphrase)
                await self._store_encryption_creds(cleaned, clear_verified=key_changed)
            return

        await self._store_encryption_creds(cleaned, clear_verified=False)
        try:
            await self._pull_locked(trigger_gc=False)
        except Exception as exc:
            await _abort(exc, rollback=True)
            raise

    async def _verify_encryption_snapshot_locked(
        self,
        *,
        target: int,
        snap: _UploadedSnapshot,
        device_id: str,
        prev_hwm: int,
    ) -> None:
        try:
            if not await self._is_auto_gc_active_for_chat(target):
                return
            verified_entry = self._as_verified(snap)
            if not await self._verify_checkpoint_readback(
                chat_id=target,
                snapshot=verified_entry,
                device_id=device_id,
                local_encrypted=True,
            ):
                return
            async with self._db.write_session() as session:
                await self._record_verified_snapshot(session, verified_entry)
                if snap.message_id == prev_hwm + 1:
                    await SettingRepo(session).set(sync_log.HWM_KEY, str(snap.message_id))
        except Exception:
            logger.warning(
                "sync: encrypted snapshot read-back verification failed",
                exc_info=True,
            )

    async def configure_encryption(
        self, passphrase: str, *, push_snapshot: bool = True
    ) -> SyncStatus:
        """Transactionally enable, rotate (P1 -> P2), or recover E2EE sync."""
        cleaned = passphrase.strip()
        if len(cleaned) < MIN_SYNC_PASSPHRASE_LEN:
            raise ValueError(
                f"Sync passphrase must be at least {MIN_SYNC_PASSPHRASE_LEN} characters"
            )
        if len(cleaned) > MAX_SYNC_PASSPHRASE_LEN:
            raise ValueError(
                f"Sync passphrase must be at most {MAX_SYNC_PASSPHRASE_LEN} characters"
            )

        async with self._lock:
            async with self._db.session() as session:
                settings = SettingRepo(session)
                enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
                was_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
                prev_salt = await settings.get(sync_log.KDF_SALT_KEY)
                prev_verified = await settings.get(sync_log.VERIFIED_SNAPSHOTS_KEY)
                device_id = await sync_log.get_device_id(session)
            prev_passphrase = self._load_passphrase()

            if not enabled:
                key_changed = (not was_encrypted) or (
                    bool(prev_passphrase) and cleaned != prev_passphrase
                )
                await self._store_encryption_creds(cleaned, clear_verified=key_changed)
                self._last_error = None
                self._worker.clear_error()
                return await self.status()

            target = await self._target_chat_id()
            if target is not None and not await self._reader.is_allowed_chat(target):
                raise ChatNotAllowedError("Sync channel must be an owned channel or Saved Messages")

            await self._verify_encryption_transition_locked(
                cleaned=cleaned,
                was_encrypted=was_encrypted,
                prev_salt=prev_salt,
                prev_passphrase=prev_passphrase,
                prev_verified=prev_verified,
            )
            self._last_error = None
            self._worker.clear_error()
            pushed_snapshot = False
            if push_snapshot:
                async with self._db.session() as session:
                    prev_hwm = await self._get_int(SettingRepo(session), sync_log.HWM_KEY)
                try:
                    snap = await self._push_snapshot_core_locked(chat_id=target)
                    pushed_snapshot = snap is not None
                except Exception as exc:
                    self._last_error = str(exc)
                    logger.warning("sync: encrypted snapshot push failed", exc_info=True)
                    async with self._db.write_session() as session:
                        await SettingRepo(session).set(sync_log.PENDING_SNAPSHOT_KEY, "1")
                    self._worker.schedule(delay=5.0)
                    snap = None
                if snap is not None and target is not None and not self._worker.is_flushing:
                    await self._verify_encryption_snapshot_locked(
                        target=target, snap=snap, device_id=device_id, prev_hwm=prev_hwm
                    )
            if not pushed_snapshot:
                async with self._db.session() as session:
                    pending = await sync_log.count_pending_ops(session)
                if pending > 0:
                    self._worker.schedule(delay=0.5)
        return await self.status()

    async def disable_encryption(self) -> SyncStatus:
        """Clear the sync passphrase from keyring and revert new pushes to plaintext."""
        async with self._lock, self._db.write_session() as session:
            settings = SettingRepo(session)
            await settings.delete(sync_log.ENCRYPTED_KEY)
            await settings.delete(sync_log.KDF_SALT_KEY)
            await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
        self._passphrase_store.clear()
        sync_crypto.clear_key_cache()
        self._last_error = None
        self._worker.clear_error()
        return await self.status()

    def clear_secrets(self) -> None:
        """Clear runtime key cache and keyring passphrase on logout."""
        self._passphrase_store.clear()
        sync_crypto.clear_key_cache()
        self._last_error = None
        self._worker.clear_error()

    async def _crypto_config_for_write(self) -> tuple[bool, str | None, bytes | None]:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
            raw_salt = await settings.get(sync_log.KDF_SALT_KEY)
        if not encrypted:
            return False, None, None
        passphrase = self._load_passphrase()
        if not passphrase:
            raise SyncEncryptionKeyMissingError(
                "Sync encryption is enabled, but the sync passphrase is missing "
                "from the OS keyring."
            )
        salt: bytes | None = None
        if raw_salt:
            try:
                candidate = bytes.fromhex(raw_salt)
                if len(candidate) == sync_crypto.SALT_BYTES:
                    salt = candidate
            except ValueError:
                salt = None
        if salt is None:
            salt = sync_crypto.generate_salt()
            async with self._db.write_session() as session:
                await SettingRepo(session).set(sync_log.KDF_SALT_KEY, salt.hex())
        return True, passphrase, salt

    async def segment_count(self) -> SegmentCount:
        """Count WAL segments in the target chat so the UI can nudge the user to
        prune old sync files. Skips the Telegram scan when sync is disabled,
        Auto-GC is active on an owned broadcast channel, or the threshold is 0.
        """
        async with self._db.session() as session:
            settings = SettingRepo(session)
            enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
            threshold = await self._warn_threshold(settings)
            configured_chat = await self._chat_id_setting(settings)
            auto_gc_supported = (
                configured_chat is not None
                and (await settings.get(sync_log.AUTO_GC_SUPPORTED_KEY)) == "1"
            )
            auto_gc_enabled = (await settings.get(sync_log.AUTO_GC_KEY)) != "0"
        if not enabled:
            return SegmentCount(count=0, threshold=threshold, over=False, chat_id=None)
        if auto_gc_supported and auto_gc_enabled:
            return SegmentCount(count=0, threshold=0, over=False, chat_id=configured_chat)
        if threshold <= 0:
            return SegmentCount(count=0, threshold=threshold, over=False, chat_id=None)
        chat_id = await self._target_chat_id()
        count = await self._reader.count_sync_segments(chat_id=chat_id, stop_at=threshold + 1)
        return SegmentCount(
            count=count,
            threshold=threshold,
            over=count > threshold,
            chat_id=chat_id,
        )

    # ----- background triggers -------------------------------------------- #

    def schedule_push(self, delay: float = 2.5) -> None:
        """Schedule a debounced best-effort push on the running event loop."""
        self._worker.schedule(delay=delay)

    def schedule_gc(self, delay: float = _GC_COMPACT_DELAY) -> None:
        """Schedule a deferred background compaction/GC sweep."""
        self._worker.schedule_gc(delay=delay)

    def notify_unlocked(self) -> None:
        """Resume any background push or GC sweep deferred while the app was locked."""
        self._worker.notify_unlocked()

    async def cancel_scheduled(self, *, clear_error: bool = True) -> None:
        """Cancel any pending debounced push/GC timer or task (used on logout)."""
        if clear_error:
            self._last_error = None
        self._gc_consecutive_batches = 0
        await self._worker.cancel(clear_error=clear_error)

    async def flush(self, timeout: float = 5.0) -> None:
        """Cancel pending debounce/GC timers and flush queued ops best-effort."""
        await self._worker.flush(timeout=timeout)

    # ----- transport ------------------------------------------------------- #

    async def _target_chat_id(self) -> int | None:
        """The chat the WAL lives in: the configured channel, else Saved Messages."""
        async with self._db.session() as session:
            configured = await self._chat_id_setting(SettingRepo(session))
        if configured is not None:
            return configured
        info = await self._reader.get_saved_messages()
        return info.chat_id if info else None

    async def _upload_segment_with_hash(
        self, chat_id: int, epoch: int, device_id: str, payload: dict[str, Any]
    ) -> tuple[int, str, str]:
        if not await self._reader.is_allowed_chat(chat_id):
            raise ChatNotAllowedError("Sync channel must be an owned channel or Saved Messages")
        encrypted, passphrase, salt = await self._crypto_config_for_write()
        kind = payload["kind"]
        inner: dict[str, Any] = {"kind": kind, "ops": payload["ops"]}
        if "tombstones" in payload:
            inner["tombstones"] = payload["tombstones"]
        if "compacted_up_to_msg_id" in payload:
            inner["compacted_up_to_msg_id"] = payload["compacted_up_to_msg_id"]

        if kind == KIND_SNAPSHOT:
            use_compression = True
        else:
            raw_len = len(json.dumps(inner, separators=(",", ":")).encode("utf-8"))
            use_compression = raw_len >= _COMPRESS_MIN_BYTES

        if encrypted:
            assert passphrase is not None and salt is not None
            if use_compression:
                wire_payload = await asyncio.to_thread(
                    sync_crypto.encrypt_segment_v4,
                    epoch=epoch,
                    device_id=device_id,
                    body=inner,
                    passphrase=passphrase,
                    salt=salt,
                )
            else:
                wire_payload = await asyncio.to_thread(
                    sync_crypto.encrypt_segment,
                    epoch=epoch,
                    device_id=device_id,
                    body=inner,
                    passphrase=passphrase,
                    salt=salt,
                )
        elif use_compression:
            wire_payload = await asyncio.to_thread(
                sync_crypto.encode_plain_v3,
                epoch=epoch,
                device_id=device_id,
                body=inner,
            )
        else:
            wire_payload = payload

        body = json.dumps(wire_payload, separators=(",", ":")).encode("utf-8")
        sha256 = hashlib.sha256(body).hexdigest()
        suffix = f"snap-{uuid.uuid4().hex[:8]}" if kind == KIND_SNAPSHOT else uuid.uuid4().hex[:8]
        name = f"{SYNC_FILE_PREFIX}e{epoch:06d}-{suffix}.json"
        msg_id = await self._writer.upload_file(chat_id, io.BytesIO(body), name)
        return int(msg_id), name, sha256

    async def _upload_segment(
        self, chat_id: int, epoch: int, device_id: str, payload: dict[str, Any]
    ) -> tuple[int, str]:
        msg_id, name, _ = await self._upload_segment_with_hash(chat_id, epoch, device_id, payload)
        return msg_id, name

    async def push(self) -> PushResult:
        """Upload all queued local ops as one segment; drop them once sent."""
        async with self._lock:
            try:
                result = await self._push_locked()
            except Exception as exc:
                self._last_error = str(exc)
                raise
            self._last_error = None
            self._worker.clear_error()
            return result

    async def _verify_pending_snapshot_locked(
        self,
        *,
        chat_id: int,
        snap: _UploadedSnapshot,
        device_id: str,
        prev_hwm: int,
    ) -> None:
        try:
            if not await self._is_auto_gc_active_for_chat(chat_id):
                return
            async with self._db.session() as session:
                local_encrypted = (await SettingRepo(session).get(sync_log.ENCRYPTED_KEY)) == "1"
            verified_entry = self._as_verified(snap)
            if not await self._verify_checkpoint_readback(
                chat_id=chat_id,
                snapshot=verified_entry,
                device_id=device_id,
                local_encrypted=local_encrypted,
            ):
                return
            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                await self._record_verified_snapshot(session, verified_entry)
                if snap.message_id == prev_hwm + 1:
                    await settings.set(sync_log.HWM_KEY, str(snap.message_id))
                if snap.compacted_up_to_msg_id > 0:
                    await settings.set(sync_log.PENDING_GC_KEY, "1")
            if snap.compacted_up_to_msg_id > 0:
                self._worker.schedule_gc(delay=float(GC_GRACE_SECONDS))
        except Exception:
            logger.warning("sync: pending snapshot read-back verification failed", exc_info=True)

    async def _push_locked(self) -> PushResult:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            pending_snapshot = (await settings.get(sync_log.PENDING_SNAPSHOT_KEY)) == "1"
            ids, ops = await sync_log.list_pending_ops(session)
        if not pending_snapshot and not ops:
            return PushResult(pushed_ops=0, segment_uploaded=False)
        chat_id = await self._target_chat_id()
        if chat_id is None:
            return PushResult(pushed_ops=0, segment_uploaded=False)
        if pending_snapshot:
            async with self._db.session() as session:
                prev_hwm = await self._get_int(SettingRepo(session), sync_log.HWM_KEY)
            snap = await self._push_snapshot_core_locked(chat_id=chat_id)
            uploaded_snapshot = snap is not None
            if uploaded_snapshot and ids:
                async with self._db.write_session() as session:
                    await SyncOpRepo(session).delete_ids(ids)
            if snap is not None and not self._worker.is_flushing:
                await self._verify_pending_snapshot_locked(
                    chat_id=chat_id, snap=snap, device_id=device_id, prev_hwm=prev_hwm
                )
            return PushResult(
                pushed_ops=len(ops) if uploaded_snapshot else 0,
                segment_uploaded=uploaded_snapshot,
            )
        await self._upload_segment(
            chat_id,
            epoch,
            device_id,
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": epoch,
                "device_id": device_id,
                "kind": KIND_OPS,
                "ops": ops,
            },
        )
        async with self._db.write_session() as session:
            await SyncOpRepo(session).delete_ids(ids)
            await self._bump_segment_count(session)
            await self._stamp_last_synced(session)
        if not self._worker.is_flushing:
            await self._check_legacy_gc_migration_locked(chat_id)
            await self._schedule_post_activity_compaction(chat_id)
        return PushResult(pushed_ops=len(ops), segment_uploaded=True)

    async def push_snapshot(self) -> bool:
        """Upload the whole current tree as a compaction snapshot segment."""
        async with self._lock:
            try:
                uploaded = await self._push_snapshot_locked()
            except Exception as exc:
                self._last_error = str(exc)
                raise
            self._last_error = None
            self._worker.clear_error()
            return uploaded

    async def _push_snapshot_core_locked(
        self,
        *,
        chat_id: int | None = None,
        compacted_up_to_msg_id: int | None = None,
        clear_pending_flag: bool = True,
    ) -> _UploadedSnapshot | None:
        target = chat_id if chat_id is not None else await self._target_chat_id()
        if target is None:
            return None
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            hwm = await self._get_int(settings, sync_log.HWM_KEY)
            pending_ids, _ = await sync_log.list_pending_ops(session)
            ops = await sync_log.build_snapshot_ops(session)
            tombstones = await sync_log.build_snapshot_tombstones(session)
        compacted_id = hwm if compacted_up_to_msg_id is None else compacted_up_to_msg_id
        msg_id, name, sha256 = await self._upload_segment_with_hash(
            target,
            epoch,
            device_id,
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": epoch,
                "device_id": device_id,
                "kind": KIND_SNAPSHOT,
                "ops": ops,
                "tombstones": tombstones,
                "compacted_up_to_msg_id": compacted_id,
            },
        )
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            if pending_ids:
                await SyncOpRepo(session).delete_ids(pending_ids)
            if clear_pending_flag:
                await settings.set(_SEGMENT_COUNT_KEY, "0")
                await settings.delete(sync_log.PENDING_SNAPSHOT_KEY)
                await settings.delete(sync_log.PENDING_COMPACT_KEY)
            await self._stamp_last_synced(session)
        return _UploadedSnapshot(
            message_id=msg_id,
            file_name=name,
            sha256=sha256,
            epoch=epoch,
            compacted_up_to_msg_id=compacted_id,
        )

    async def _push_snapshot_segment_locked(
        self, *, chat_id: int | None = None
    ) -> tuple[int, str] | None:
        snap = await self._push_snapshot_core_locked(chat_id=chat_id)
        if snap is None:
            return None
        return snap.message_id, snap.file_name

    async def _push_snapshot_locked(self, *, chat_id: int | None = None) -> bool:
        return (await self._push_snapshot_segment_locked(chat_id=chat_id)) is not None

    async def prepare_prune_plan(self) -> PrunePlan:
        """Publish a consolidated checkpoint snapshot (with tombstones) and return
        the exact older WAL segments the user may safely delete in Telegram.

        Strictly append-only: never deletes any message on Telegram.
        """
        async with self._lock:
            async with self._db.session() as session:
                settings = SettingRepo(session)
                enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
                configured_chat = await self._chat_id_setting(settings)
                encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
            if not enabled:
                raise ValueError("Folder sync is disabled")
            target = await self._target_chat_id()
            if target is None:
                raise ValueError("Sync chat unavailable")
            # Ensure encryption credentials are present before pulling/pushing.
            await self._crypto_config_for_write()
            await self._pull_locked(trigger_gc=False)
            async with self._db.session() as session:
                pulled_hwm = await self._get_int(SettingRepo(session), sync_log.HWM_KEY)
                pending_ids, _ = await sync_log.list_pending_ops(session)
            uploaded = await self._push_snapshot_segment_locked(chat_id=target)
            if uploaded is None:
                raise ValueError("Sync chat unavailable")
            checkpoint_id, checkpoint_name = uploaded
            segments = await self._reader.list_sync_segments(chat_id=target, min_id=0)
            has_unpulled_before_checkpoint = any(
                pulled_hwm < s.message_id < checkpoint_id for s in segments
            )
            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                if pending_ids:
                    await SyncOpRepo(session).delete_ids(pending_ids)
                if not has_unpulled_before_checkpoint and checkpoint_id > pulled_hwm:
                    await settings.set(sync_log.HWM_KEY, str(checkpoint_id))
            prunable = [
                PruneSegment(message_id=s.message_id, file_name=s.file_name)
                for s in segments
                if s.message_id <= pulled_hwm and s.message_id < checkpoint_id
            ]
            self._last_error = None
            self._worker.clear_error()
            return PrunePlan(
                chat_id=configured_chat,
                checkpoint=PruneSegment(message_id=checkpoint_id, file_name=checkpoint_name),
                prunable=prunable,
                total_segments=len(segments),
                prunable_count=len(prunable),
                encrypted=encrypted,
            )

    async def _maybe_snapshot(self, chat_id: int) -> None:
        async with self._db.session() as session:
            count = await self._get_int(SettingRepo(session), _SEGMENT_COUNT_KEY)
        if count >= COMPACT_EVERY:
            try:
                await self._push_snapshot_locked(chat_id=chat_id)
            except Exception:  # compaction is best-effort; never fail a push over it
                logger.warning("sync: snapshot compaction failed", exc_info=True)

    async def _schedule_post_activity_compaction(
        self, chat_id: int, *, allow_inline_snapshot: bool = True
    ) -> None:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            configured = await self._chat_id_setting(settings)
            auto_gc_supported = (
                configured is not None
                and configured == chat_id
                and (await settings.get(sync_log.AUTO_GC_SUPPORTED_KEY)) == "1"
            )
            auto_gc_enabled = (await settings.get(sync_log.AUTO_GC_KEY)) != "0"
            count = await self._get_int(settings, _SEGMENT_COUNT_KEY)
            pending_compact = (await settings.get(sync_log.PENDING_COMPACT_KEY)) == "1"
            pending_gc = (await settings.get(sync_log.PENDING_GC_KEY)) == "1"
        if auto_gc_supported and auto_gc_enabled:
            if count >= COMPACT_EVERY or pending_compact or pending_gc:
                self._worker.schedule_gc(delay=_GC_COMPACT_DELAY)
        elif allow_inline_snapshot and count >= COMPACT_EVERY:
            await self._maybe_snapshot(chat_id)

    async def _check_legacy_gc_migration_locked(self, target: int) -> None:
        if self._worker.is_flushing:
            return
        async with self._db.session() as session:
            settings = SettingRepo(session)
            configured = await self._chat_id_setting(settings)
            auto_gc_enabled = (await settings.get(sync_log.AUTO_GC_KEY)) != "0"
            migrated = (await settings.get(sync_log.GC_MIGRATED_KEY)) == "1"
            current_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            verified_list = _parse_verified_snapshots(
                await settings.get(sync_log.VERIFIED_SNAPSHOTS_KEY)
            )
        if configured is None or configured != target or not auto_gc_enabled or migrated:
            return
        try:
            if not await self._is_auto_gc_active_for_chat(target):
                return
            has_verified_cp = any(cp.epoch == current_epoch for cp in verified_list)
            seg_count = (
                0
                if has_verified_cp
                else await self._reader.count_sync_segments(chat_id=target, stop_at=COMPACT_EVERY)
            )
            needs_compact = seg_count >= COMPACT_EVERY
            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                await settings.set(sync_log.GC_MIGRATED_KEY, "1")
                if needs_compact:
                    await settings.set(sync_log.PENDING_COMPACT_KEY, "1")
            if needs_compact:
                self._worker.schedule_gc(delay=_GC_COMPACT_DELAY)
        except Exception:
            logger.debug("sync: legacy GC migration probe deferred", exc_info=True)

    @staticmethod
    def _as_verified(snap: _UploadedSnapshot, *, draining: bool = False) -> _VerifiedSnapshot:
        return _VerifiedSnapshot(
            msg_id=snap.message_id,
            epoch=snap.epoch,
            compacted_up_to_msg_id=snap.compacted_up_to_msg_id,
            sha256=snap.sha256,
            draining=draining,
        )

    async def _set_verified_draining(
        self, session: AsyncSession, cp: _VerifiedSnapshot, draining: bool
    ) -> None:
        await self._record_verified_snapshot(
            session,
            _VerifiedSnapshot(
                msg_id=cp.msg_id,
                epoch=cp.epoch,
                compacted_up_to_msg_id=cp.compacted_up_to_msg_id,
                sha256=cp.sha256,
                draining=draining,
            ),
        )

    async def _record_verified_snapshot(
        self, session: AsyncSession, entry: _VerifiedSnapshot
    ) -> None:
        settings = SettingRepo(session)
        existing = _parse_verified_snapshots(await settings.get(sync_log.VERIFIED_SNAPSHOTS_KEY))
        existing.append(entry)
        await settings.set(sync_log.VERIFIED_SNAPSHOTS_KEY, _serialize_verified_snapshots(existing))

    async def _verify_checkpoint_readback(
        self,
        *,
        chat_id: int,
        snapshot: _VerifiedSnapshot,
        device_id: str,
        local_encrypted: bool,
    ) -> bool:
        try:
            downloaded = await self._reader.download_document_bytes(
                snapshot.msg_id, chat_id=chat_id
            )
        except DocumentTooLargeError:
            logger.warning(
                "sync: checkpoint %d read-back exceeded size cap; aborting GC", snapshot.msg_id
            )
            return False
        if downloaded is None:
            logger.warning(
                "sync: checkpoint %d unavailable on read-back; aborting GC", snapshot.msg_id
            )
            return False
        if hashlib.sha256(downloaded).hexdigest() != snapshot.sha256:
            logger.warning(
                "sync: checkpoint %d read-back SHA-256 mismatch; aborting GC", snapshot.msg_id
            )
            return False
        try:
            decoded = await self._decode_segment_async(
                downloaded,
                device_id,
                local_epoch=snapshot.epoch,
                local_encrypted=local_encrypted,
                include_self=True,
            )
        except (SyncDecryptionError, SyncEnvelopeError):
            logger.warning(
                "sync: checkpoint %d read-back decode failed; aborting GC",
                snapshot.msg_id,
                exc_info=True,
            )
            return False
        if (
            decoded is None
            or decoded.get("kind") != KIND_SNAPSHOT
            or int(decoded["epoch"]) != snapshot.epoch
            or _effective_compacted_up_to(decoded, snapshot.msg_id)
            != snapshot.compacted_up_to_msg_id
        ):
            logger.warning(
                "sync: checkpoint %d read-back metadata mismatch; aborting GC", snapshot.msg_id
            )
            return False
        return True

    async def _compact_locked(self, target: int) -> _VerifiedSnapshot | None:
        await self._crypto_config_for_write()
        await self._pull_locked(trigger_gc=False)
        async with self._db.session() as session:
            settings = SettingRepo(session)
            pulled_hwm = await self._get_int(settings, sync_log.HWM_KEY)
            device_id = await sync_log.get_device_id(session)
            local_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
        snap = await self._push_snapshot_core_locked(
            chat_id=target,
            compacted_up_to_msg_id=pulled_hwm,
            clear_pending_flag=False,
        )
        if snap is None:
            return None
        verified = self._as_verified(snap)
        if not await self._verify_checkpoint_readback(
            chat_id=target,
            snapshot=verified,
            device_id=device_id,
            local_encrypted=local_encrypted,
        ):
            return None
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            await settings.set(_SEGMENT_COUNT_KEY, "0")
            await settings.delete(sync_log.PENDING_SNAPSHOT_KEY)
            await settings.delete(sync_log.PENDING_COMPACT_KEY)
            if snap.message_id == pulled_hwm + 1:
                await settings.set(sync_log.HWM_KEY, str(snap.message_id))
            await self._record_verified_snapshot(session, verified)
            await settings.set(sync_log.PENDING_GC_KEY, "1")
        return verified

    def _compute_gc_cutoff(
        self,
        segments: Sequence[SyncSegment],
        current_cp: _VerifiedSnapshot,
        prev_cp: _VerifiedSnapshot | None,
        current_epoch: int,
    ) -> tuple[int, bool]:
        hard_cutoff = min(current_cp.compacted_up_to_msg_id, current_cp.msg_id - 1)
        if prev_cp is not None:
            intermediate = sum(
                1
                for s in segments
                if prev_cp.msg_id < s.message_id < current_cp.msg_id
                and _segment_epoch_from_name(s.file_name) == current_epoch
            )
            if current_cp.draining or intermediate > MAX_INTERMEDIATE_DELTAS:
                return hard_cutoff, True
            return min(hard_cutoff, prev_cp.msg_id - 1), False
        preceding = sum(
            1
            for s in segments
            if s.message_id <= hard_cutoff
            and _segment_epoch_from_name(s.file_name) == current_epoch
        )
        if current_cp.draining or preceding > MAX_INTERMEDIATE_DELTAS:
            return hard_cutoff, True
        return -1, False

    def _select_gc_candidates(
        self,
        segments: Sequence[SyncSegment],
        verified_snapshots: Sequence[_VerifiedSnapshot],
        current_epoch: int,
    ) -> tuple[list[SyncSegment], _VerifiedSnapshot | None, bool, bool]:
        present_ids = {s.message_id for s in segments}
        in_epoch = [
            cp
            for cp in verified_snapshots
            if cp.epoch == current_epoch and cp.msg_id in present_ids
        ]
        in_epoch.sort(key=lambda cp: cp.msg_id)
        if not in_epoch:
            return [], None, False, False
        current_cp = in_epoch[-1]
        prev_cp = in_epoch[-2] if len(in_epoch) >= _MIN_BACKUP_CHECKPOINTS else None
        protected_ids = {current_cp.msg_id}
        if prev_cp is not None:
            protected_ids.add(prev_cp.msg_id)

        effective_cutoff, drain_mode = self._compute_gc_cutoff(
            segments, current_cp, prev_cp, current_epoch
        )
        candidates: list[SyncSegment] = []
        for seg in segments:
            if seg.message_id in protected_ids:
                continue
            seg_epoch = _segment_epoch_from_name(seg.file_name)
            if seg_epoch is None:
                continue
            if (seg_epoch < current_epoch and seg.message_id < current_cp.msg_id) or (
                seg_epoch == current_epoch and seg.message_id <= effective_cutoff
            ):
                candidates.append(seg)
        return candidates, current_cp, drain_mode, prev_cp is None

    async def _clear_gc_pending_locked(
        self, current_cp: _VerifiedSnapshot | None, *, clear_draining: bool
    ) -> None:
        self._gc_consecutive_batches = 0
        async with self._db.write_session() as session:
            await SettingRepo(session).delete(sync_log.PENDING_GC_KEY)
            if clear_draining and current_cp is not None:
                await self._set_verified_draining(session, current_cp, False)

    async def _delete_gc_batch_locked(
        self,
        *,
        target: int,
        eligible_now: Sequence[SyncSegment],
        waiting_grace: Sequence[tuple[SyncSegment, float]],
        current_cp: _VerifiedSnapshot,
        drain_mode: bool,
    ) -> float | None:
        batch = [s.message_id for s in eligible_now[:GC_BATCH_LIMIT]]
        try:
            deleted = await self._writer.delete_channel_sync_segments(target, batch)
        except SyncDeleteNotAllowedError:
            logger.warning("sync: GC refused by transport for chat %s; disabling Auto-GC", target)
            self._gc_consecutive_batches = 0
            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                await settings.set(sync_log.AUTO_GC_SUPPORTED_KEY, "0")
                await settings.delete(sync_log.PENDING_GC_KEY)
            return None
        remaining_eligible = len(eligible_now) - len(batch)
        if deleted > 0 and remaining_eligible > 0:
            async with self._db.write_session() as session:
                await SettingRepo(session).set(sync_log.PENDING_GC_KEY, "1")
            self._gc_consecutive_batches += 1
            if self._gc_consecutive_batches < GC_MAX_BATCHES_PER_RUN:
                return _GC_NEXT_BATCH_DELAY
            self._gc_consecutive_batches = 0
            return _GC_BURST_COOLDOWN_SECONDS
        if waiting_grace:
            self._gc_consecutive_batches = 0
            async with self._db.write_session() as session:
                await SettingRepo(session).set(sync_log.PENDING_GC_KEY, "1")
            return self._grace_retry_delay(waiting_grace)
        await self._clear_gc_pending_locked(current_cp, clear_draining=drain_mode)
        return None

    async def run_gc_sweep(self) -> float | None:
        """Run one compaction/GC sweep cycle; return delay in seconds if more work remains."""
        async with self._lock:
            return await self._run_gc_sweep_locked()

    async def _execute_gc_candidates_locked(
        self,
        *,
        target: int,
        candidates: Sequence[SyncSegment],
        current_cp: _VerifiedSnapshot,
        drain_mode: bool,
    ) -> float | None:
        eligible_now, waiting_grace = self._partition_gc_grace(candidates)
        if drain_mode and eligible_now and not current_cp.draining:
            async with self._db.write_session() as session:
                await self._set_verified_draining(session, current_cp, True)
        if eligible_now:
            return await self._delete_gc_batch_locked(
                target=target,
                eligible_now=eligible_now,
                waiting_grace=waiting_grace,
                current_cp=current_cp,
                drain_mode=drain_mode,
            )
        if waiting_grace:
            self._gc_consecutive_batches = 0
            async with self._db.write_session() as session:
                await SettingRepo(session).set(sync_log.PENDING_GC_KEY, "1")
            return self._grace_retry_delay(waiting_grace)
        await self._clear_gc_pending_locked(current_cp, clear_draining=drain_mode)
        return None

    async def _run_gc_sweep_locked(self) -> float | None:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
            count = await self._get_int(settings, _SEGMENT_COUNT_KEY)
            pending_compact = (await settings.get(sync_log.PENDING_COMPACT_KEY)) == "1"
            pending_gc = (await settings.get(sync_log.PENDING_GC_KEY)) == "1"
        target = await self._target_chat_id() if enabled else None
        if target is None or not await self._is_auto_gc_active_for_chat(target):
            return None

        just_verified_id: int | None = None
        if count >= COMPACT_EVERY or pending_compact:
            verified = await self._compact_locked(target)
            if verified is None:
                return None
            just_verified_id = verified.msg_id
            pending_gc = True
        if not pending_gc:
            return None

        async with self._db.session() as session:
            settings = SettingRepo(session)
            current_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            device_id = await sync_log.get_device_id(session)
            local_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
            verified_list = _parse_verified_snapshots(
                await settings.get(sync_log.VERIFIED_SNAPSHOTS_KEY)
            )

        segments = await self._reader.list_sync_segments(chat_id=target, min_id=0)
        candidates, current_cp, drain_mode, single_cp = self._select_gc_candidates(
            segments, verified_list, current_epoch
        )
        if current_cp is None or not candidates:
            await self._clear_gc_pending_locked(
                current_cp, clear_draining=bool(current_cp and current_cp.draining)
            )
            return None

        if (
            (drain_mode or single_cp)
            and current_cp.msg_id != just_verified_id
            and not await self._verify_checkpoint_readback(
                chat_id=target,
                snapshot=current_cp,
                device_id=device_id,
                local_encrypted=local_encrypted,
            )
        ):
            async with self._db.write_session() as session:
                remaining_cps = [c for c in verified_list if c.msg_id != current_cp.msg_id]
                await SettingRepo(session).set(
                    sync_log.VERIFIED_SNAPSHOTS_KEY,
                    _serialize_verified_snapshots(remaining_cps),
                )
            return None

        return await self._execute_gc_candidates_locked(
            target=target,
            candidates=candidates,
            current_cp=current_cp,
            drain_mode=drain_mode,
        )

    def _partition_gc_grace(
        self, candidates: Sequence[SyncSegment]
    ) -> tuple[list[SyncSegment], list[tuple[SyncSegment, float]]]:
        now = self._now_utc()
        eligible_now: list[SyncSegment] = []
        waiting_grace: list[tuple[SyncSegment, float]] = []
        for seg in candidates:
            if seg.date is None:
                continue
            seg_date = (
                seg.date.replace(tzinfo=UTC)
                if seg.date.tzinfo is None
                else seg.date.astimezone(UTC)
            )
            age = (now - seg_date).total_seconds()
            if age >= GC_GRACE_SECONDS:
                eligible_now.append(seg)
            else:
                waiting_grace.append((seg, GC_GRACE_SECONDS - age))
        return eligible_now, waiting_grace

    def _grace_retry_delay(self, waiting_grace: Sequence[tuple[SyncSegment, float]]) -> float:
        min_rem = min(rem for _, rem in waiting_grace)
        capped = max(1.0, min(min_rem, float(GC_GRACE_SECONDS)))
        span_ms = int((_GC_GRACE_JITTER_MAX - _GC_GRACE_JITTER_MIN) * 1000)
        jitter = _GC_GRACE_JITTER_MIN + secrets.randbelow(span_ms + 1) / 1000.0
        return capped + jitter

    async def pull(self) -> PullResult:
        """Read, merge and acknowledge every segment newer than the watermark."""
        async with self._lock:
            try:
                result = await self._pull_locked()
            except Exception as exc:
                self._last_error = str(exc)
                raise
            self._last_error = None
            return result

    async def _find_covering_snapshot(
        self,
        segments: Sequence[SyncSegment],
        *,
        start_idx: int,
        missing_id: int,
        device_id: str,
        epoch_now: int,
        chat_id: int | None,
        local_encrypted: bool,
        skip_ids: set[int],
    ) -> tuple[int, bytes, dict[str, Any]] | None:
        snap_first = [
            i
            for i in range(start_idx, len(segments))
            if segments[i].message_id not in skip_ids and "-snap-" in segments[i].file_name
        ]
        fallback = [
            i
            for i in range(start_idx, len(segments))
            if segments[i].message_id not in skip_ids and "-snap-" not in segments[i].file_name
        ]
        last_decrypt_error: SyncDecryptionError | None = None
        for group in (snap_first, fallback):
            for cand_idx in group:
                cand = segments[cand_idx]
                try:
                    cand_data = await self._reader.download_document_bytes(
                        cand.message_id, chat_id=chat_id
                    )
                except DocumentTooLargeError:
                    continue
                if cand_data is None:
                    continue
                try:
                    decoded = await self._decode_segment_async(
                        cand_data,
                        device_id,
                        local_epoch=epoch_now,
                        local_encrypted=local_encrypted,
                        include_self=True,
                    )
                except SyncDecryptionError as exc:
                    last_decrypt_error = exc
                    continue
                compacted_to = (
                    _effective_compacted_up_to(decoded, cand.message_id)
                    if decoded is not None and decoded.get("kind") == KIND_SNAPSHOT
                    else None
                )
                if compacted_to is not None and compacted_to >= missing_id:
                    assert decoded is not None
                    return cand_idx, cand_data, decoded
        if last_decrypt_error is not None:
            raise last_decrypt_error
        return None

    async def _advance_hwm_only(self, message_id: int) -> int:
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            await settings.set(sync_log.HWM_KEY, str(message_id))
            return await self._get_int(settings, sync_log.EPOCH_KEY)

    async def _apply_pre_applied_snapshot_locked(
        self,
        *,
        snap_seg: SyncSegment,
        snap_data: bytes,
        snap_payload: dict[str, Any],
        hwm_msg_id: int,
        pre_applied_snapshots: dict[int, int],
    ) -> tuple[int, bool, int]:
        snap_compacted_to = _effective_compacted_up_to(snap_payload, snap_seg.message_id)
        assert snap_compacted_to is not None
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            local_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            applied, changed = await self._merge_decoded(session, snap_payload, local_epoch)
            await self._record_verified_snapshot(
                session,
                _VerifiedSnapshot(
                    msg_id=snap_seg.message_id,
                    epoch=int(snap_payload["epoch"]),
                    compacted_up_to_msg_id=snap_compacted_to,
                    sha256=hashlib.sha256(snap_data).hexdigest(),
                ),
            )
            await settings.set(_SEGMENT_COUNT_KEY, "0")
            # Keep HWM at hwm_msg_id so a crash before intermediate deltas still replays them.
            await settings.set(sync_log.HWM_KEY, str(hwm_msg_id))
            new_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
        pre_applied_snapshots[snap_seg.message_id] = snap_compacted_to
        return applied, changed, new_epoch

    async def _handle_missing_segment_locked(
        self,
        segments: Sequence[SyncSegment],
        *,
        idx: int,
        device_id: str,
        epoch_now: int,
        chat_id: int | None,
        local_encrypted: bool,
        pre_applied_snapshots: dict[int, int],
    ) -> tuple[bool, int, bool, int]:
        missing_id = segments[idx].message_id
        if any(comp_to >= missing_id for comp_to in pre_applied_snapshots.values()):
            return True, 0, False, await self._advance_hwm_only(missing_id)
        covering = await self._find_covering_snapshot(
            segments,
            start_idx=idx + 1,
            missing_id=missing_id,
            device_id=device_id,
            epoch_now=epoch_now,
            chat_id=chat_id,
            local_encrypted=local_encrypted,
            skip_ids=set(pre_applied_snapshots),
        )
        if covering is None:
            logger.warning(
                "sync: segment %d unavailable; stopping without advancing watermark",
                missing_id,
            )
            return False, 0, False, epoch_now
        snap_idx, snap_data, snap_payload = covering
        applied, changed, new_epoch = await self._apply_pre_applied_snapshot_locked(
            snap_seg=segments[snap_idx],
            snap_data=snap_data,
            snap_payload=snap_payload,
            hwm_msg_id=missing_id,
            pre_applied_snapshots=pre_applied_snapshots,
        )
        return True, applied, changed, new_epoch

    async def _commit_decoded_segment_locked(
        self,
        *,
        segment: SyncSegment,
        resolved_data: bytes,
        payload: dict[str, Any] | None,
    ) -> tuple[int, bool, int]:
        async with self._db.write_session() as session:
            settings = SettingRepo(session)
            local_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
            applied, changed = await self._merge_decoded(session, payload, local_epoch)
            if payload is not None:
                if payload["kind"] == KIND_SNAPSHOT:
                    await settings.set(_SEGMENT_COUNT_KEY, "0")
                    compacted_to = _effective_compacted_up_to(payload, segment.message_id)
                    if compacted_to is not None:
                        await self._record_verified_snapshot(
                            session,
                            _VerifiedSnapshot(
                                msg_id=segment.message_id,
                                epoch=int(payload["epoch"]),
                                compacted_up_to_msg_id=compacted_to,
                                sha256=hashlib.sha256(resolved_data).hexdigest(),
                            ),
                        )
                elif payload["kind"] == KIND_OPS and int(payload["epoch"]) >= local_epoch:
                    await self._bump_segment_count(session)
            await settings.set(sync_log.HWM_KEY, str(segment.message_id))
            new_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
        return applied, changed, new_epoch

    async def _read_pull_cursor_locked(self) -> tuple[str, int, int, bool]:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            hwm = await self._get_int(settings, sync_log.HWM_KEY)
            epoch_now = await self._get_int(settings, sync_log.EPOCH_KEY)
            local_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
        return device_id, hwm, epoch_now, local_encrypted

    async def _process_pull_segment_locked(
        self,
        segments: Sequence[SyncSegment],
        *,
        idx: int,
        device_id: str,
        epoch_now: int,
        chat_id: int | None,
        local_encrypted: bool,
        pre_applied_snapshots: dict[int, int],
    ) -> tuple[bool, int, int, bool, int]:
        segment = segments[idx]
        if segment.message_id in pre_applied_snapshots:
            return True, idx, 0, False, await self._advance_hwm_only(segment.message_id)
        try:
            data = await self._reader.download_document_bytes(segment.message_id, chat_id=chat_id)
        except DocumentTooLargeError as exc:
            logger.warning("sync: discarding oversized segment %d: %s", segment.message_id, exc)
            return True, idx, 0, False, await self._advance_hwm_only(segment.message_id)
        if data is None:
            recovered, applied, changed, new_epoch = await self._handle_missing_segment_locked(
                segments,
                idx=idx,
                device_id=device_id,
                epoch_now=epoch_now,
                chat_id=chat_id,
                local_encrypted=local_encrypted,
                pre_applied_snapshots=pre_applied_snapshots,
            )
            return recovered, idx, applied, changed, new_epoch
        # Decode/decrypt off-loop before opening the SQLite write transaction.
        try:
            payload = await self._decode_segment_async(
                data,
                device_id,
                local_epoch=epoch_now,
                local_encrypted=local_encrypted,
            )
        except SyncDecryptionError as exc:
            next_idx, applied, changed, new_epoch = await self._handle_decrypt_error_locked(
                segments,
                idx=idx,
                data=data,
                device_id=device_id,
                epoch_now=epoch_now,
                chat_id=chat_id,
                local_encrypted=local_encrypted,
                pre_applied_snapshots=pre_applied_snapshots,
                orig_error=exc,
            )
            return True, next_idx, applied, changed, new_epoch
        applied, changed, new_epoch = await self._commit_decoded_segment_locked(
            segment=segment, resolved_data=data, payload=payload
        )
        return True, idx, applied, changed, new_epoch

    async def _pull_locked(self, *, trigger_gc: bool = True) -> PullResult:
        chat_id = await self._target_chat_id()
        device_id, hwm, epoch_now, local_encrypted = await self._read_pull_cursor_locked()
        segments = await self._reader.list_sync_segments(chat_id=chat_id, min_id=hwm)
        total_applied = 0
        any_changed = False
        processed = 0
        idx = 0
        pre_applied_snapshots: dict[int, int] = {}
        try:
            while idx < len(segments):
                keep_going, idx, applied, changed, epoch_now = (
                    await self._process_pull_segment_locked(
                        segments,
                        idx=idx,
                        device_id=device_id,
                        epoch_now=epoch_now,
                        chat_id=chat_id,
                        local_encrypted=local_encrypted,
                        pre_applied_snapshots=pre_applied_snapshots,
                    )
                )
                if not keep_going:
                    break
                total_applied += applied
                any_changed = any_changed or changed
                processed += 1
                idx += 1
            if processed:
                async with self._db.write_session() as session:
                    await self._stamp_last_synced(session)
        except SyncDecryptionError:
            if not local_encrypted:
                # Fail closed: prevent plaintext pushes into an encrypted sync channel.
                async with self._db.write_session() as session:
                    settings = SettingRepo(session)
                    await settings.set(sync_log.ENCRYPTED_KEY, "1")
                    await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
            raise
        finally:
            if any_changed:
                revision.bump()
        if trigger_gc and chat_id is not None and not self._worker.is_flushing:
            await self._check_legacy_gc_migration_locked(chat_id)
            await self._schedule_post_activity_compaction(chat_id, allow_inline_snapshot=False)
        return PullResult(
            applied=total_applied,
            segments=processed,
            epoch=epoch_now,
            changed=any_changed,
        )

    async def _handle_decrypt_error_locked(
        self,
        segments: Sequence[SyncSegment],
        *,
        idx: int,
        data: bytes,
        device_id: str,
        epoch_now: int,
        chat_id: int | None,
        local_encrypted: bool,
        pre_applied_snapshots: dict[int, int],
        orig_error: SyncDecryptionError,
    ) -> tuple[int, int, bool, int]:
        failed_msg_id = segments[idx].message_id
        if any(comp_to >= failed_msg_id for comp_to in pre_applied_snapshots.values()):
            return idx, 0, False, await self._advance_hwm_only(failed_msg_id)
        failed_epoch = self._outer_epoch(data, device_id)
        min_epoch = max(epoch_now, failed_epoch if failed_epoch is not None else 0)
        recovery = await self._find_recovery_snapshot(
            segments,
            start_idx=idx + 1,
            min_epoch=min_epoch,
            failed_msg_id=failed_msg_id,
            device_id=device_id,
            chat_id=chat_id,
            require_encrypted=local_encrypted,
            skip_ids=set(pre_applied_snapshots),
        )
        if recovery is None:
            raise orig_error
        snap_idx, snap_data, snap_payload = recovery
        if int(snap_payload["epoch"]) > min_epoch:
            applied, changed, new_epoch = await self._commit_decoded_segment_locked(
                segment=segments[snap_idx], resolved_data=snap_data, payload=snap_payload
            )
            return snap_idx, applied, changed, new_epoch
        # Same-epoch recovery (P1 -> P2): pre-apply the covering snapshot while
        # keeping HWM at failed_msg_id so intermediate P2 deltas are not skipped.
        applied, changed, new_epoch = await self._apply_pre_applied_snapshot_locked(
            snap_seg=segments[snap_idx],
            snap_data=snap_data,
            snap_payload=snap_payload,
            hwm_msg_id=failed_msg_id,
            pre_applied_snapshots=pre_applied_snapshots,
        )
        return idx, applied, changed, new_epoch

    def _outer_epoch(
        self, data: bytes, device_id: str, *, include_self: bool = False
    ) -> int | None:
        parsed = self._parse_outer_segment(data, device_id, include_self=include_self)
        if parsed is None:
            return None
        return int(parsed[1]["epoch"])

    @staticmethod
    def _partition_recovery_candidates(
        segments: Sequence[SyncSegment],
        *,
        start_idx: int,
        min_epoch: int,
        excluded: set[int],
    ) -> tuple[list[int], list[int]]:
        snap_first: list[int] = []
        fallback: list[int] = []
        for cand_idx in range(len(segments) - 1, start_idx - 1, -1):
            cand = segments[cand_idx]
            if cand.message_id in excluded:
                continue
            name_epoch = _segment_epoch_from_name(cand.file_name)
            if name_epoch is not None and name_epoch < min_epoch:
                continue
            if "-snap-" in cand.file_name:
                snap_first.append(cand_idx)
            else:
                fallback.append(cand_idx)
        return snap_first, fallback

    async def _try_decode_recovery_snapshot(
        self,
        cand: SyncSegment,
        *,
        min_epoch: int,
        device_id: str,
        chat_id: int | None,
        require_encrypted: bool,
    ) -> tuple[bytes, dict[str, Any]] | None:
        try:
            data = await self._reader.download_document_bytes(cand.message_id, chat_id=chat_id)
        except DocumentTooLargeError:
            data = None
        parsed = self._parse_outer_segment(data, device_id) if data is not None else None
        if data is None or parsed is None:
            return None
        version, outer = parsed
        if int(outer["epoch"]) < min_epoch or (
            require_encrypted and version not in _ENCRYPTED_VERSIONS
        ):
            return None
        try:
            decoded = await self._decode_segment_async(
                data,
                device_id,
                local_epoch=min_epoch,
                local_encrypted=require_encrypted,
            )
        except SyncDecryptionError:
            decoded = None
        if decoded is None or decoded.get("kind") != KIND_SNAPSHOT:
            return None
        return data, decoded

    async def _find_recovery_snapshot(
        self,
        segments: Sequence[SyncSegment],
        *,
        start_idx: int,
        min_epoch: int,
        failed_msg_id: int,
        device_id: str,
        chat_id: int | None,
        require_encrypted: bool,
        skip_ids: set[int] | None = None,
    ) -> tuple[int, bytes, dict[str, Any]] | None:
        snap_first, fallback = self._partition_recovery_candidates(
            segments, start_idx=start_idx, min_epoch=min_epoch, excluded=skip_ids or set()
        )
        same_epoch_match: tuple[int, bytes, dict[str, Any]] | None = None
        for group in (snap_first, fallback):
            for cand_idx in group:
                cand = segments[cand_idx]
                loaded = await self._try_decode_recovery_snapshot(
                    cand,
                    min_epoch=min_epoch,
                    device_id=device_id,
                    chat_id=chat_id,
                    require_encrypted=require_encrypted,
                )
                if loaded is None:
                    continue
                data, decoded = loaded
                if int(decoded["epoch"]) > min_epoch:
                    return cand_idx, data, decoded
                compacted_to = _effective_compacted_up_to(decoded, cand.message_id)
                if compacted_to is not None and compacted_to >= failed_msg_id:
                    same_epoch_match = (cand_idx, data, decoded)
            has_higher_fallback = group is snap_first and any(
                (ep := _segment_epoch_from_name(segments[i].file_name)) is None or ep > min_epoch
                for i in fallback
            )
            if same_epoch_match is not None and not has_higher_fallback:
                return same_epoch_match
        return same_epoch_match

    def _parse_outer_segment(
        self, data: bytes, device_id: str, *, include_self: bool = False
    ) -> tuple[int, dict[str, Any]] | None:
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            logger.warning("sync: discarding malformed segment (invalid JSON/UTF-8)")
            return None
        try:
            if not isinstance(payload, dict):
                raise _SegmentValidationError("root is not an object")
            version = payload.get("corbula_sync")
            if not _is_int(version) or version not in _SUPPORTED_VERSIONS:
                raise _SegmentValidationError(f"unsupported version {version!r}")
            epoch = payload.get("epoch")
            if not _is_int(epoch) or epoch < 0:
                raise _SegmentValidationError("invalid epoch")
            seg_device = payload.get("device_id")
            _require(_is_nonempty_str(seg_device, _MAX_DEVICE_LEN), "invalid device_id")
            if not include_self and seg_device == device_id:
                return None  # our own segment, echoed back — already applied locally
            return int(version), payload
        except _SegmentValidationError as exc:
            logger.warning("sync: discarding malformed segment (%s)", exc)
            return None

    async def _decode_envelope_body(
        self, version: int, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        if version == SEGMENT_VERSION:
            return payload
        try:
            if version == SEGMENT_VERSION_V3_PLAIN:
                inner = await asyncio.to_thread(sync_crypto.decode_plain_v3, payload)
            elif version == SEGMENT_VERSION_V2:
                inner = await asyncio.to_thread(
                    sync_crypto.decrypt_segment, payload, self._load_passphrase()
                )
            else:
                inner = await asyncio.to_thread(
                    sync_crypto.decrypt_segment_v4, payload, self._load_passphrase()
                )
        except SyncEnvelopeError as exc:
            logger.warning("sync: discarding malformed v%d segment (%s)", version, exc)
            return None
        return self._unwrap_inner_payload(version, payload, inner)

    async def _decode_segment_async(
        self,
        data: bytes,
        device_id: str,
        *,
        local_epoch: int = 0,
        local_encrypted: bool = False,
        include_self: bool = False,
    ) -> dict[str, Any] | None:
        """Parse, optionally decompress/decrypt (v2/v3/v4), and validate a segment."""
        parsed = self._parse_outer_segment(data, device_id, include_self=include_self)
        if parsed is None:
            return None
        version, payload = parsed
        if int(payload["epoch"]) < local_epoch:
            return None  # superseded generation; skip decryption and merge
        if local_encrypted and version not in _ENCRYPTED_VERSIONS:
            logger.warning(
                "sync: rejecting plaintext v%d segment while encryption is enabled", version
            )
            return None
        decoded = await self._decode_envelope_body(version, payload)
        if decoded is None:
            return None
        try:
            _validate_segment_body(decoded)
        except _SegmentValidationError as exc:
            logger.warning("sync: discarding malformed segment (%s)", exc)
            return None
        return decoded

    def _unwrap_inner_payload(
        self, version: int, outer: dict[str, Any], inner: dict[str, Any]
    ) -> dict[str, Any]:
        merged: dict[str, Any] = {
            "corbula_sync": version,
            "epoch": outer["epoch"],
            "device_id": outer["device_id"],
            "kind": inner.get("kind"),
            "ops": inner.get("ops"),
        }
        if "tombstones" in inner:
            merged["tombstones"] = inner["tombstones"]
        if "compacted_up_to_msg_id" in inner:
            merged["compacted_up_to_msg_id"] = inner["compacted_up_to_msg_id"]
        return merged

    async def _merge_decoded(
        self, session: AsyncSession, payload: dict[str, Any] | None, local_epoch: int
    ) -> tuple[int, bool]:
        if payload is None:
            return 0, False
        seg_epoch = int(payload["epoch"])
        if seg_epoch < local_epoch:
            return 0, False  # superseded generation
        ops: list[dict[str, Any]] = payload["ops"]
        tombstones: list[dict[str, Any]] = payload.get("tombstones") or []
        await self._observe_hlcs(session, ops, tombstones)
        if seg_epoch > local_epoch:
            if payload["kind"] == KIND_SNAPSHOT:
                await sync_log.replace_with_snapshot(session, ops, tombstones=tombstones)
                await SettingRepo(session).set(sync_log.EPOCH_KEY, str(seg_epoch))
                return len(ops), True
            applied = await sync_log.apply_remote_ops(session, ops)
            await SettingRepo(session).set(sync_log.EPOCH_KEY, str(seg_epoch))
            return applied, True
        merge_ops = (
            ops + sync_log.tombstones_to_ops(tombstones)
            if payload["kind"] == KIND_SNAPSHOT and tombstones
            else ops
        )
        applied = await sync_log.apply_remote_ops(session, merge_ops)
        return applied, applied > 0

    async def _observe_hlcs(
        self,
        session: AsyncSession,
        ops: Sequence[dict[str, Any]],
        tombstones: Sequence[dict[str, Any]] = (),
    ) -> None:
        stamps = [str(o["hlc"]) for o in ops] + [str(t["hlc"]) for t in tombstones]
        latest = max(stamps, default="")
        if latest:
            await sync_log.observe_hlc(session, latest)

    async def _peek_remote_max_epoch_locked(self, chat_id: int) -> tuple[int, int]:
        segments = await self._reader.list_sync_segments(chat_id=chat_id, min_id=0)
        if not segments:
            return 0, 0
        max_msg_id = max(s.message_id for s in segments)
        candidates: list[SyncSegment] = list(segments[-_EPOCH_PEEK_TAIL:])
        seen_ids = {s.message_id for s in candidates}
        highest_name_epoch = -1
        highest_name_seg: SyncSegment | None = None
        for seg in segments:
            name_epoch = _segment_epoch_from_name(seg.file_name)
            if name_epoch is not None and name_epoch >= highest_name_epoch:
                highest_name_epoch = name_epoch
                highest_name_seg = seg
        if highest_name_seg is not None and highest_name_seg.message_id not in seen_ids:
            candidates.append(highest_name_seg)

        max_outer_epoch = 0
        for seg in candidates:
            try:
                data = await self._reader.download_document_bytes(seg.message_id, chat_id=chat_id)
            except DocumentTooLargeError:
                continue
            if data is None:
                continue
            outer_epoch = self._outer_epoch(data, "", include_self=True)
            if outer_epoch is not None and outer_epoch > max_outer_epoch:
                max_outer_epoch = outer_epoch
        return max_outer_epoch, max_msg_id

    async def _push_epoch_auto_gc_checkpoints_locked(
        self,
        *,
        target: int,
        max_remote_msg_id: int,
        device_id: str,
        local_encrypted: bool,
    ) -> None:
        try:
            c1 = await self._push_snapshot_core_locked(
                chat_id=target,
                compacted_up_to_msg_id=max_remote_msg_id,
                clear_pending_flag=False,
            )
            if c1 is None:
                return
            c1_verified = self._as_verified(c1)
            if not await self._verify_checkpoint_readback(
                chat_id=target,
                snapshot=c1_verified,
                device_id=device_id,
                local_encrypted=local_encrypted,
            ):
                self._last_error = "Epoch reset checkpoint read-back verification failed"
                if not self._worker.is_flushing:
                    self._worker.schedule(delay=5.0)
                return
            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                await settings.delete(sync_log.PENDING_SNAPSHOT_KEY)
                await settings.delete(sync_log.PENDING_COMPACT_KEY)
                await settings.set(_SEGMENT_COUNT_KEY, "0")
                cur_hwm = await self._get_int(settings, sync_log.HWM_KEY)
                if c1.message_id == max_remote_msg_id + 1 and c1.message_id > cur_hwm:
                    await settings.set(sync_log.HWM_KEY, str(c1.message_id))
                await self._record_verified_snapshot(session, c1_verified)
                if max_remote_msg_id > 0:
                    await settings.set(sync_log.PENDING_GC_KEY, "1")
                await self._stamp_last_synced(session)
            self._last_error = None
            self._worker.clear_error()
            if max_remote_msg_id > 0:
                self._worker.schedule_gc(delay=float(GC_GRACE_SECONDS))
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("sync: epoch snapshot push failed", exc_info=True)
            if not self._worker.is_flushing:
                self._worker.schedule(delay=5.0)
            return

        await self._push_redundant_c2_locked(
            target=target,
            c1_msg_id=c1.message_id,
            max_remote_msg_id=max_remote_msg_id,
            device_id=device_id,
            local_encrypted=local_encrypted,
        )

    async def _push_redundant_c2_locked(
        self,
        *,
        target: int,
        c1_msg_id: int,
        max_remote_msg_id: int,
        device_id: str,
        local_encrypted: bool,
    ) -> None:
        try:
            c2 = await self._push_snapshot_core_locked(
                chat_id=target, compacted_up_to_msg_id=max_remote_msg_id
            )
            if c2 is None:
                return
            c2_verified = self._as_verified(c2)
            if await self._verify_checkpoint_readback(
                chat_id=target,
                snapshot=c2_verified,
                device_id=device_id,
                local_encrypted=local_encrypted,
            ):
                async with self._db.write_session() as session:
                    settings = SettingRepo(session)
                    await self._record_verified_snapshot(session, c2_verified)
                    cur_hwm = await self._get_int(settings, sync_log.HWM_KEY)
                    if cur_hwm == c1_msg_id and c2.message_id == c1_msg_id + 1:
                        await settings.set(sync_log.HWM_KEY, str(c2.message_id))
        except Exception:
            logger.warning("sync: redundant epoch checkpoint C2 failed", exc_info=True)

    async def reset_epoch_and_push(self) -> int:
        """Bump the epoch above both local and remote history and push a fresh
        snapshot. Persists ``sync_pending_snapshot=1`` until the upload succeeds
        so transient failures retry on the next push."""
        async with self._lock:
            await self._crypto_config_for_write()
            target = await self._target_chat_id()
            if target is not None and not await self._reader.is_allowed_chat(target):
                raise ChatNotAllowedError("Sync channel must be an owned channel or Saved Messages")
            max_remote_epoch = 0
            max_remote_msg_id = 0
            auto_gc_active = False
            if target is not None:
                try:
                    max_remote_epoch, max_remote_msg_id = await self._peek_remote_max_epoch_locked(
                        target
                    )
                except Exception as exc:
                    self._last_error = str(exc)
                    raise
                auto_gc_active = await self._is_auto_gc_active_for_chat(target)

            async with self._db.write_session() as session:
                settings = SettingRepo(session)
                device_id = await sync_log.get_device_id(session)
                local_encrypted = (await settings.get(sync_log.ENCRYPTED_KEY)) == "1"
                local_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
                cur_hwm = await self._get_int(settings, sync_log.HWM_KEY)
                epoch = max(local_epoch, max_remote_epoch) + 1
                await settings.set(sync_log.EPOCH_KEY, str(epoch))
                await settings.set(sync_log.PENDING_SNAPSHOT_KEY, "1")
                if max_remote_msg_id > cur_hwm:
                    await settings.set(sync_log.HWM_KEY, str(max_remote_msg_id))
                await settings.delete(sync_log.VERIFIED_SNAPSHOTS_KEY)
                await settings.delete(sync_log.PENDING_COMPACT_KEY)
                await SyncOpRepo(session).clear()
                await SyncTombstoneRepo(session).clear()

            if target is not None and auto_gc_active:
                await self._push_epoch_auto_gc_checkpoints_locked(
                    target=target,
                    max_remote_msg_id=max_remote_msg_id,
                    device_id=device_id,
                    local_encrypted=local_encrypted,
                )
                return epoch

            try:
                await self._push_snapshot_core_locked(
                    chat_id=target, compacted_up_to_msg_id=max_remote_msg_id
                )
                self._last_error = None
                self._worker.clear_error()
            except Exception as exc:  # pending flag stays set so the next push completes it
                self._last_error = str(exc)
                logger.warning("sync: epoch snapshot push failed", exc_info=True)
                if not self._worker.is_flushing:
                    self._worker.schedule(delay=5.0)
            return epoch

    # ----- misc ------------------------------------------------------------ #

    async def _bump_segment_count(self, session: AsyncSession) -> None:
        settings = SettingRepo(session)
        count = await self._get_int(settings, _SEGMENT_COUNT_KEY)
        await settings.set(_SEGMENT_COUNT_KEY, str(count + 1))

    async def _stamp_last_synced(self, session: AsyncSession) -> None:
        await SettingRepo(session).set(sync_log.LAST_AT_KEY, datetime.now(UTC).isoformat())
