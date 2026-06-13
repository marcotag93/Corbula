"""Op-log primitives for cross-machine structure sync.

This module is the shared core of the sync engine, deliberately free of any
Telegram dependency so it can be unit-tested against a plain SQLite session and
imported by both :class:`FolderService` (which *records* local mutations) and
:class:`SyncService` (which *pushes / pulls / merges* them) without a cycle.

Model
-----
Every structure mutation is one **op**, addressed by machine-independent ids
(folder ``uid``; items by their Telegram-global ``(chat_id, message_id)``):

* ``upsert_folder`` — full folder state (covers create / rename / move /
  reorder / recolour / set-upload-channel).
* ``delete_folder`` — a per-uid tombstone.
* ``link_item`` / ``unlink_item`` — folder membership of a Telegram message.

Each op carries a hybrid-logical-clock stamp (:mod:`sync_clock`). Merges are
**last-writer-wins**: an incoming op applies only when its hlc beats the stored
``last_hlc`` of its target (or the tombstone that shadows it). Replaying any set
of ops in any order converges to the same materialised tree.

Local ops are queued in ``sync_ops`` for upload, then deleted once pushed.
Remote ops are applied straight to the live tables (folders / items) and never
stored here — the high-watermark prevents reprocessing.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import VirtualFolder
from ..db.repositories import (
    FolderItemRepo,
    SettingRepo,
    SyncOpRepo,
    SyncTombstoneRepo,
    VirtualFolderRepo,
)
from . import sync_clock

# settings keys
DEVICE_ID_KEY = "sync_device_id"
HLC_KEY = "sync_hlc"
EPOCH_KEY = "sync_epoch"
HWM_KEY = "sync_hwm_msg_id"
ENABLED_KEY = "sync_enabled"
DEVICE_NAME_KEY = "sync_device_name"
LAST_AT_KEY = "sync_last_at"
# Telegram chat the WAL segments live in. Absent = Saved Messages (the default).
CHAT_ID_KEY = "sync_chat_id"
# Segment count past which the UI nudges the user to prune the WAL. 0 = never.
WARN_THRESHOLD_KEY = "sync_warn_threshold"

OP_UPSERT_FOLDER = "upsert_folder"
OP_DELETE_FOLDER = "delete_folder"
OP_LINK_ITEM = "link_item"
OP_UNLINK_ITEM = "unlink_item"

_DEFER = object()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _item_ref(folder_uid: str, chat_id: int, message_id: int) -> str:
    return f"{folder_uid}:{chat_id}:{message_id}"


async def get_device_id(session: AsyncSession) -> str:
    """The stable per-install device id, created on first use."""
    settings = SettingRepo(session)
    existing = await settings.get(DEVICE_ID_KEY)
    if existing:
        return existing
    device_id = uuid.uuid4().hex[:12]
    await settings.set(DEVICE_ID_KEY, device_id)
    return device_id


async def advance_hlc(session: AsyncSession, *, now_ms: int | None = None) -> str:
    """Stamp a fresh local event and persist the advanced clock."""
    settings = SettingRepo(session)
    device_id = await get_device_id(session)
    last = await settings.get(HLC_KEY)
    stamp = sync_clock.tick(last, _now_ms() if now_ms is None else now_ms, device_id)
    await settings.set(HLC_KEY, stamp)
    return stamp


async def observe_hlc(session: AsyncSession, remote: str, *, now_ms: int | None = None) -> str:
    """Fold a remote stamp into the local clock (receive event)."""
    settings = SettingRepo(session)
    device_id = await get_device_id(session)
    last = await settings.get(HLC_KEY)
    stamp = sync_clock.merge(last, remote, _now_ms() if now_ms is None else now_ms, device_id)
    await settings.set(HLC_KEY, stamp)
    return stamp


# --------------------------------------------------------------------------- #
# Recording local ops (called by FolderService, inside its own transaction).
# --------------------------------------------------------------------------- #


async def _append(session: AsyncSession, op_type: str, hlc: str, fields: dict[str, Any]) -> None:
    await SyncOpRepo(session).append(
        op_id=uuid.uuid4().hex, hlc=hlc, op_type=op_type, payload=json.dumps(fields)
    )


async def record_folder_upsert(session: AsyncSession, folder: VirtualFolder) -> str:
    """Queue an ``upsert_folder`` for a just-mutated local folder and stamp it."""
    repo = VirtualFolderRepo(session)
    parent_uid: str | None = None
    if folder.parent_id is not None:
        parent = await repo.get(folder.parent_id)
        parent_uid = parent.uid if parent else None
    hlc = await advance_hlc(session)
    await repo.set_last_hlc(folder.id, hlc)
    await _append(
        session,
        OP_UPSERT_FOLDER,
        hlc,
        {
            "uid": folder.uid,
            "parent_uid": parent_uid,
            "name": folder.name,
            "sort_order": folder.sort_order,
            "icon": folder.icon,
            "color": folder.color,
            "upload_chat_id": folder.upload_chat_id,
        },
    )
    return hlc


async def record_folder_upsert_by_id(session: AsyncSession, folder_id: int) -> None:
    """Re-read a folder and queue an ``upsert_folder`` (for repo-level updates)."""
    folder = await VirtualFolderRepo(session).get(folder_id)
    if folder is not None:
        await record_folder_upsert(session, folder)


async def record_folder_deletes(session: AsyncSession, uids: list[str]) -> None:
    tomb = SyncTombstoneRepo(session)
    for uid in uids:
        hlc = await advance_hlc(session)
        await tomb.upsert("folder", uid, hlc)
        await _append(session, OP_DELETE_FOLDER, hlc, {"uid": uid})


async def record_link(
    session: AsyncSession, folder_uid: str, chat_id: int, message_id: int, item_id: int
) -> None:
    hlc = await advance_hlc(session)
    await FolderItemRepo(session).set_last_hlc(item_id, hlc)
    await _append(
        session,
        OP_LINK_ITEM,
        hlc,
        {"folder_uid": folder_uid, "chat_id": chat_id, "message_id": message_id},
    )


async def record_unlink(
    session: AsyncSession, folder_uid: str, chat_id: int, message_id: int
) -> None:
    hlc = await advance_hlc(session)
    await SyncTombstoneRepo(session).upsert("item", _item_ref(folder_uid, chat_id, message_id), hlc)
    await _append(
        session,
        OP_UNLINK_ITEM,
        hlc,
        {"folder_uid": folder_uid, "chat_id": chat_id, "message_id": message_id},
    )


async def list_pending_ops(session: AsyncSession) -> tuple[list[int], list[dict[str, Any]]]:
    """Return ``(row_ids, ops)`` for everything queued for upload."""
    rows = await SyncOpRepo(session).list_pending()
    ids = [r.id for r in rows]
    ops = [{"t": r.op_type, "hlc": r.hlc, **json.loads(r.payload)} for r in rows]
    return ids, ops


# --------------------------------------------------------------------------- #
# Applying remote ops (merge) — last-writer-wins by hlc.
# --------------------------------------------------------------------------- #


async def _apply_upsert(
    repo: VirtualFolderRepo,
    tomb: SyncTombstoneRepo,
    op: dict[str, Any],
    *,
    force_root: bool,
) -> object:
    uid = op["uid"]
    hlc = op["hlc"]
    grave = await tomb.get("folder", uid)
    if grave is not None and grave.hlc >= hlc:
        return False  # deleted at/after this op — stays gone
    parent_uid = op.get("parent_uid")
    if parent_uid is None:
        parent_id: int | None = None
    else:
        parent = await repo.get_by_uid(parent_uid)
        if parent is None:
            if not force_root:
                return _DEFER  # parent not materialised yet; retry
            parent_id = None
        else:
            parent_id = parent.id
    existing = await repo.get_by_uid(uid)
    if existing is None:
        await repo.insert_synced(
            uid=uid,
            parent_id=parent_id,
            name=op["name"],
            sort_order=op.get("sort_order", 0),
            icon=op.get("icon"),
            color=op.get("color"),
            upload_chat_id=op.get("upload_chat_id"),
            last_hlc=hlc,
        )
    else:
        if existing.last_hlc is not None and existing.last_hlc >= hlc:
            return False
        await repo.update_synced(
            existing.id,
            parent_id=parent_id,
            name=op["name"],
            sort_order=op.get("sort_order", 0),
            icon=op.get("icon"),
            color=op.get("color"),
            upload_chat_id=op.get("upload_chat_id"),
            last_hlc=hlc,
        )
    if grave is not None:  # resurrected by a newer op — drop the stale tombstone
        await tomb.delete("folder", uid)
    return True


async def _apply_delete(
    repo: VirtualFolderRepo, tomb: SyncTombstoneRepo, op: dict[str, Any]
) -> bool:
    uid = op["uid"]
    hlc = op["hlc"]
    await tomb.upsert("folder", uid, hlc)
    existing = await repo.get_by_uid(uid)
    if existing is None:
        return False
    if existing.last_hlc is not None and existing.last_hlc > hlc:
        return False  # a newer edit wins; keep the folder
    await repo.delete(existing.id)  # cascades to subfolders + item links
    return True


async def _apply_link(
    repo: VirtualFolderRepo,
    items: FolderItemRepo,
    tomb: SyncTombstoneRepo,
    op: dict[str, Any],
) -> bool:
    folder_uid = op["folder_uid"]
    chat_id = int(op["chat_id"])
    message_id = int(op["message_id"])
    hlc = op["hlc"]
    ref = _item_ref(folder_uid, chat_id, message_id)
    grave = await tomb.get("item", ref)
    if grave is not None and grave.hlc >= hlc:
        return False
    folder = await repo.get_by_uid(folder_uid)
    if folder is None:
        return False  # folder gone — nothing to link into
    existing = await items.get_by_ref(folder.id, chat_id, message_id)
    if existing is not None:
        if existing.last_hlc is not None and existing.last_hlc >= hlc:
            return False
        await items.set_last_hlc(existing.id, hlc)
    else:
        created = await items.link(folder.id, chat_id, message_id)
        await items.set_last_hlc(created.id, hlc)
    if grave is not None:
        await tomb.delete("item", ref)
    return True


async def _apply_unlink(
    repo: VirtualFolderRepo,
    items: FolderItemRepo,
    tomb: SyncTombstoneRepo,
    op: dict[str, Any],
) -> bool:
    folder_uid = op["folder_uid"]
    chat_id = int(op["chat_id"])
    message_id = int(op["message_id"])
    hlc = op["hlc"]
    ref = _item_ref(folder_uid, chat_id, message_id)
    await tomb.upsert("item", ref, hlc)
    folder = await repo.get_by_uid(folder_uid)
    if folder is None:
        return False
    existing = await items.get_by_ref(folder.id, chat_id, message_id)
    if existing is None:
        return False
    if existing.last_hlc is not None and existing.last_hlc > hlc:
        return False  # a newer link wins
    await items.unlink_by_ref(folder.id, chat_id, message_id)
    return True


async def _apply_folder_ops(
    repo: VirtualFolderRepo, tomb: SyncTombstoneRepo, folder_ops: list[dict[str, Any]]
) -> int:
    """Apply sorted folder ops; a fixpoint loop resolves children whose parent
    op arrives later, then any still-orphaned folder is attached to the root."""
    applied = 0
    deferred: list[dict[str, Any]] = []
    for op in folder_ops:
        if op["t"] == OP_DELETE_FOLDER:
            applied += int(bool(await _apply_delete(repo, tomb, op)))
            continue
        result = await _apply_upsert(repo, tomb, op, force_root=False)
        if result is _DEFER:
            deferred.append(op)
        else:
            applied += int(bool(result))

    progress = True
    while deferred and progress:
        progress = False
        still: list[dict[str, Any]] = []
        for op in deferred:
            result = await _apply_upsert(repo, tomb, op, force_root=False)
            if result is _DEFER:
                still.append(op)
            else:
                progress = True
                applied += int(bool(result))
        deferred = still
    for op in deferred:  # unresolved parents: attach to root so nothing is lost
        applied += int(bool(await _apply_upsert(repo, tomb, op, force_root=True)))
    return applied


async def apply_remote_ops(session: AsyncSession, ops: list[dict[str, Any]]) -> int:
    """Merge a batch of remote ops into the live tables. Returns ops applied.

    Folder ops run first (a fixpoint loop resolves parents that arrive before
    their children), then item ops. All in hlc order so LWW is deterministic.
    """
    repo = VirtualFolderRepo(session)
    items = FolderItemRepo(session)
    tomb = SyncTombstoneRepo(session)

    folder_ops = sorted(
        (o for o in ops if o["t"] in (OP_UPSERT_FOLDER, OP_DELETE_FOLDER)),
        key=lambda o: o["hlc"],
    )
    item_ops = sorted(
        (o for o in ops if o["t"] in (OP_LINK_ITEM, OP_UNLINK_ITEM)),
        key=lambda o: o["hlc"],
    )

    applied = await _apply_folder_ops(repo, tomb, folder_ops)
    for op in item_ops:
        if op["t"] == OP_LINK_ITEM:
            applied += int(bool(await _apply_link(repo, items, tomb, op)))
        else:
            applied += int(bool(await _apply_unlink(repo, items, tomb, op)))
    return applied


# --------------------------------------------------------------------------- #
# Snapshots (compaction + epoch reset).
# --------------------------------------------------------------------------- #


async def build_snapshot_ops(session: AsyncSession) -> list[dict[str, Any]]:
    """Express the whole live tree as a self-contained op set (for a snapshot
    segment). Each op reuses the row's own ``last_hlc`` so LWW stays correct;
    rows never synced get a fresh stamp."""
    repo = VirtualFolderRepo(session)
    items = FolderItemRepo(session)
    folders = list(await repo.list_all())
    by_id = {f.id: f for f in folders}
    ops: list[dict[str, Any]] = []
    for folder in folders:
        hlc = folder.last_hlc or await advance_hlc(session)
        parent_uid = by_id[folder.parent_id].uid if folder.parent_id in by_id else None
        ops.append(
            {
                "t": OP_UPSERT_FOLDER,
                "hlc": hlc,
                "uid": folder.uid,
                "parent_uid": parent_uid,
                "name": folder.name,
                "sort_order": folder.sort_order,
                "icon": folder.icon,
                "color": folder.color,
                "upload_chat_id": folder.upload_chat_id,
            }
        )
    for folder in folders:
        for item in await items.list_by_folder(folder.id):
            hlc = item.last_hlc or await advance_hlc(session)
            ops.append(
                {
                    "t": OP_LINK_ITEM,
                    "hlc": hlc,
                    "folder_uid": folder.uid,
                    "chat_id": item.chat_id,
                    "message_id": item.message_id,
                }
            )
    return ops


async def replace_with_snapshot(session: AsyncSession, ops: list[dict[str, Any]]) -> None:
    """Discard the local tree + sync bookkeeping and rebuild from a snapshot
    (used when adopting a higher-epoch structure from another machine)."""
    repo = VirtualFolderRepo(session)
    for folder in await repo.list_children(None):
        await repo.delete(folder.id)  # cascades the whole forest
    await SyncTombstoneRepo(session).clear()
    await SyncOpRepo(session).clear()
    await apply_remote_ops(session, ops)
