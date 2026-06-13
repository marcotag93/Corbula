"""Cross-machine structure sync engine.

Ties the op-log primitives (:mod:`sync_log`) to the Telegram transport. The
write-ahead log lives as a sequence of small JSON documents uploaded into the
signed-in user's **Saved Messages** — the only always-present, owned,
append-only store the app may write to (the sole sanctioned write is
``send_file``; see invariant 1). Each push appends one *segment* (a batch of
local ops, or a full snapshot for compaction / epoch reset); each pull reads
segments newer than a stored high-watermark, merges them last-writer-wins, and
advances the watermark.

``import_library`` (overwrite the whole structure) bumps an **epoch** and pushes
a snapshot; a peer that pulls a higher-epoch segment discards its local tree and
adopts the snapshot, re-syncing every machine.

This module performs Telegram I/O only through :class:`TelegramReader` (read)
and :class:`TelegramWriter` (upload) — never Telethon directly.
"""

from __future__ import annotations

import io
import json
import logging
import socket
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ..db.repositories import SettingRepo, SyncOpRepo, SyncTombstoneRepo
from ..db.session import Database, get_database
from ..telegram.readers import SYNC_FILE_PREFIX, TelegramReader
from ..telegram.uploader import TelegramWriter
from . import sync_log

logger = logging.getLogger(__name__)

SEGMENT_VERSION = 1
KIND_OPS = "ops"
KIND_SNAPSHOT = "snapshot"
# Push a compaction snapshot after this many segments so a fresh device need not
# replay the entire history.
_SNAPSHOT_EVERY = 50
_SEGMENT_COUNT_KEY = "sync_segment_count"
# Default segment count past which the UI nudges the user to prune the
# append-only WAL. User-configurable in Settings; 0 disables the nudge.
DEFAULT_SEGMENT_WARN_THRESHOLD = 100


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


@dataclass(slots=True, frozen=True)
class PullResult:
    applied: int
    segments: int
    epoch: int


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
    ) -> None:
        self._db = db or get_database()
        self._reader = reader or TelegramReader()
        self._writer = writer or TelegramWriter()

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

    async def _warn_threshold(self, settings: SettingRepo) -> int:
        return await self._get_int(
            settings, sync_log.WARN_THRESHOLD_KEY, DEFAULT_SEGMENT_WARN_THRESHOLD
        )

    async def set_settings(
        self,
        *,
        enabled: bool | None = None,
        device_name: str | None = None,
        chat_id: int | None = None,
        warn_threshold: int | None = None,
    ) -> tuple[SyncStatus, bool]:
        """Persist sync settings. Returns ``(status, needs_snapshot)`` — a fresh
        snapshot is wanted when sync becomes (or stays) enabled and the target
        chat just changed, so the new chat starts self-contained.

        ``chat_id`` of ``0``/``None`` means Saved Messages. The modal always sends
        the current selection, so it is treated as authoritative each save.
        """
        async with self._db.session() as session:
            settings = SettingRepo(session)
            was_enabled = (await settings.get(sync_log.ENABLED_KEY)) == "1"
            prev_chat = await self._chat_id_setting(settings)
            if enabled is not None:
                await settings.set(sync_log.ENABLED_KEY, "1" if enabled else "0")
            if device_name is not None:
                await settings.set(sync_log.DEVICE_NAME_KEY, device_name.strip()[:64])
            if warn_threshold is not None:
                await settings.set(sync_log.WARN_THRESHOLD_KEY, str(max(0, warn_threshold)))
            new_chat = chat_id or None
            chat_changed = new_chat != prev_chat
            if chat_changed:
                if new_chat is None:
                    await settings.delete(sync_log.CHAT_ID_KEY)
                else:
                    await settings.set(sync_log.CHAT_ID_KEY, str(new_chat))
                # A different chat is a fresh log: re-scan it from the start.
                await settings.set(sync_log.HWM_KEY, "0")
        status = await self.status()
        newly_enabled = bool(enabled) and not was_enabled
        needs_snapshot = status.enabled and (chat_changed or newly_enabled)
        return status, needs_snapshot

    async def status(self) -> SyncStatus:
        async with self._db.session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            name = await settings.get(sync_log.DEVICE_NAME_KEY) or socket.gethostname() or device_id
            pending = len((await sync_log.list_pending_ops(session))[0])
            return SyncStatus(
                enabled=(await settings.get(sync_log.ENABLED_KEY)) == "1",
                device_id=device_id,
                device_name=name,
                epoch=await self._get_int(settings, sync_log.EPOCH_KEY),
                high_watermark=await self._get_int(settings, sync_log.HWM_KEY),
                pending_ops=pending,
                last_synced_at=await settings.get(sync_log.LAST_AT_KEY),
                chat_id=await self._chat_id_setting(settings),
                warn_threshold=await self._warn_threshold(settings),
            )

    async def segment_count(self) -> SegmentCount:
        """Count WAL segments in the target chat so the UI can nudge the user to
        prune old sync files. Skips the Telegram scan (and reports
        ``over=False``) when sync is disabled or the threshold is 0 (off).
        """
        async with self._db.session() as session:
            enabled = (await SettingRepo(session).get(sync_log.ENABLED_KEY)) == "1"
            threshold = await self._warn_threshold(SettingRepo(session))
        if not enabled or threshold <= 0:
            return SegmentCount(count=0, threshold=threshold, over=False, chat_id=None)
        chat_id = await self._target_chat_id()
        count = await self._reader.count_sync_segments(chat_id=chat_id, stop_at=threshold + 1)
        return SegmentCount(
            count=count,
            threshold=threshold,
            over=count > threshold,
            chat_id=chat_id,
        )

    # ----- transport ------------------------------------------------------- #

    async def _target_chat_id(self) -> int | None:
        """The chat the WAL lives in: the configured channel, else Saved Messages."""
        async with self._db.session() as session:
            configured = await self._chat_id_setting(SettingRepo(session))
        if configured is not None:
            return configured
        info = await self._reader.get_saved_messages()
        return info.chat_id if info else None

    async def _upload_segment(
        self, chat_id: int, epoch: int, device_id: str, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        name = f"{SYNC_FILE_PREFIX}e{epoch:06d}-{uuid.uuid4().hex[:8]}.json"
        await self._writer.upload_file(chat_id, io.BytesIO(body), name)

    async def push(self) -> PushResult:
        """Upload all queued local ops as one segment; drop them once sent."""
        chat_id = await self._target_chat_id()
        if chat_id is None:
            return PushResult(pushed_ops=0, segment_uploaded=False)
        async with self._db.session() as session:
            device_id = await sync_log.get_device_id(session)
            epoch = await self._get_int(SettingRepo(session), sync_log.EPOCH_KEY)
            ids, ops = await sync_log.list_pending_ops(session)
        if not ops:
            return PushResult(pushed_ops=0, segment_uploaded=False)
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
        async with self._db.session() as session:
            await SyncOpRepo(session).delete_ids(ids)
            await self._bump_segment_count(session)
            await self._stamp_last_synced(session)
        await self._maybe_snapshot(chat_id)
        return PushResult(pushed_ops=len(ops), segment_uploaded=True)

    async def push_snapshot(self) -> bool:
        """Upload the whole current tree as a compaction snapshot segment."""
        chat_id = await self._target_chat_id()
        if chat_id is None:
            return False
        async with self._db.session() as session:
            device_id = await sync_log.get_device_id(session)
            epoch = await self._get_int(SettingRepo(session), sync_log.EPOCH_KEY)
            ops = await sync_log.build_snapshot_ops(session)
        await self._upload_segment(
            chat_id,
            epoch,
            device_id,
            {
                "corbula_sync": SEGMENT_VERSION,
                "epoch": epoch,
                "device_id": device_id,
                "kind": KIND_SNAPSHOT,
                "ops": ops,
            },
        )
        async with self._db.session() as session:
            await SettingRepo(session).set(_SEGMENT_COUNT_KEY, "0")
            await self._stamp_last_synced(session)
        return True

    async def _maybe_snapshot(self, chat_id: int) -> None:
        async with self._db.session() as session:
            count = await self._get_int(SettingRepo(session), _SEGMENT_COUNT_KEY)
        if count >= _SNAPSHOT_EVERY:
            try:
                await self.push_snapshot()
            except Exception:  # compaction is best-effort; never fail a push over it
                logger.warning("sync: snapshot compaction failed", exc_info=True)

    async def pull(self) -> PullResult:
        """Read, merge and acknowledge every segment newer than the watermark."""
        chat_id = await self._target_chat_id()
        async with self._db.session() as session:
            settings = SettingRepo(session)
            device_id = await sync_log.get_device_id(session)
            hwm = await self._get_int(settings, sync_log.HWM_KEY)
        segments = await self._reader.list_sync_segments(chat_id=chat_id, min_id=hwm)
        total_applied = 0
        epoch_now = 0
        for segment in segments:
            data = await self._reader.download_document_bytes(segment.message_id, chat_id=chat_id)
            applied = 0
            async with self._db.session() as session:
                settings = SettingRepo(session)
                local_epoch = await self._get_int(settings, sync_log.EPOCH_KEY)
                if data is not None:
                    applied = await self._merge_segment(session, data, local_epoch, device_id)
                await settings.set(sync_log.HWM_KEY, str(segment.message_id))
                epoch_now = await self._get_int(settings, sync_log.EPOCH_KEY)
            total_applied += applied
        if segments:
            async with self._db.session() as session:
                await self._stamp_last_synced(session)
        return PullResult(applied=total_applied, segments=len(segments), epoch=epoch_now)

    def _decode_segment(self, data: bytes, device_id: str) -> dict[str, Any] | None:
        """Parse + validate a segment; None if junk or our own echo."""
        try:
            payload = json.loads(data)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict) or payload.get("corbula_sync") != SEGMENT_VERSION:
            return None
        if payload.get("device_id") == device_id:
            return None  # our own segment, echoed back — already applied locally
        if not isinstance(payload.get("ops"), list):
            return None
        return payload

    async def _merge_segment(
        self, session: AsyncSession, data: bytes, local_epoch: int, device_id: str
    ) -> int:
        payload = self._decode_segment(data, device_id)
        if payload is None:
            return 0
        seg_epoch = int(payload.get("epoch", 0))
        if seg_epoch < local_epoch:
            return 0  # superseded generation
        ops = payload["ops"]
        await self._observe_hlcs(session, ops)
        if seg_epoch > local_epoch:
            if payload.get("kind") == KIND_SNAPSHOT:
                await sync_log.replace_with_snapshot(session, ops)
            else:
                await sync_log.apply_remote_ops(session, ops)
            await SettingRepo(session).set(sync_log.EPOCH_KEY, str(seg_epoch))
            return len(ops)
        return await sync_log.apply_remote_ops(session, ops)

    async def _observe_hlcs(self, session: AsyncSession, ops: list[dict[str, Any]]) -> None:
        latest = max((str(o.get("hlc", "")) for o in ops), default="")
        if latest:
            await sync_log.observe_hlc(session, latest)

    async def reset_epoch_and_push(self) -> int:
        """Bump the epoch and push the current tree as a snapshot (used after an
        import overwrites the structure). Returns the new epoch."""
        async with self._db.session() as session:
            settings = SettingRepo(session)
            epoch = await self._get_int(settings, sync_log.EPOCH_KEY) + 1
            await settings.set(sync_log.EPOCH_KEY, str(epoch))
            await SyncOpRepo(session).clear()
            await SyncTombstoneRepo(session).clear()
        try:
            await self.push_snapshot()
        except Exception:  # the local epoch is bumped; peers reconcile on next pull
            logger.warning("sync: epoch snapshot push failed", exc_info=True)
        return epoch

    # ----- misc ------------------------------------------------------------ #

    async def _bump_segment_count(self, session: AsyncSession) -> None:
        settings = SettingRepo(session)
        count = await self._get_int(settings, _SEGMENT_COUNT_KEY)
        await settings.set(_SEGMENT_COUNT_KEY, str(count + 1))

    async def _stamp_last_synced(self, session: AsyncSession) -> None:
        await SettingRepo(session).set(sync_log.LAST_AT_KEY, datetime.now(UTC).isoformat())
