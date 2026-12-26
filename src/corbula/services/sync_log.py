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
import re
import time
import unicodedata
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ..db.models import FolderItem, VirtualFolder
from ..db.repositories import (
    FolderItemRepo,
    ItemTagRepo,
    SettingRepo,
    SmartViewRepo,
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
# Set to "1" when an epoch reset still needs its snapshot uploaded.
PENDING_SNAPSHOT_KEY = "sync_pending_snapshot"
# End-to-end sync encryption state ("1" = enabled; salt stored as 32-char hex).
ENCRYPTED_KEY = "sync_encrypted"
KDF_SALT_KEY = "sync_kdf_salt"
# Local-only Auto-GC & managed sync-channel bookkeeping (never synced).
AUTO_GC_KEY = "sync_auto_gc"
AUTO_GC_SUPPORTED_KEY = "sync_auto_gc_supported"
MANAGED_CHAT_ID_KEY = "sync_managed_chat_id"
PENDING_COMPACT_KEY = "sync_pending_compact"
PENDING_GC_KEY = "sync_pending_gc"
GC_MIGRATED_KEY = "sync_gc_migrated_v1"
VERIFIED_SNAPSHOTS_KEY = "sync_verified_snapshots"

OP_UPSERT_FOLDER = "upsert_folder"
OP_DELETE_FOLDER = "delete_folder"
OP_LINK_ITEM = "link_item"
OP_UNLINK_ITEM = "unlink_item"
OP_UPSERT_SETTING = "upsert_setting"
OP_ADD_TAG = "add_tag"
OP_REMOVE_TAG = "remove_tag"
OP_UPSERT_SMART_VIEW = "upsert_smart_view"
OP_DELETE_SMART_VIEW = "delete_smart_view"

SYNCED_SETTING_KEYS: frozenset[str] = frozenset(
    {"hidden_channels", "channel_order", "channel_colors"}
)
SMART_VIEW_KINDS: frozenset[str] = frozenset({"image", "video", "audio", "doc"})
_SETTING_HLC_PREFIX = "sync_setting_hlc:"
_TAG_RE = re.compile(r"^[\w\-]{1,48}$", re.UNICODE)
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

_DEFER = object()


def normalize_tag(raw: str) -> str:
    """Normalize a tag to lowercase NFC slug form without leading ``#``."""
    nfc = unicodedata.normalize("NFC", raw)
    cleaned = re.sub(r"\s+", "-", nfc.strip().lstrip("#").strip().lower())
    if not cleaned or not _TAG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid tag: {raw!r}")
    return cleaned


def tag_ref(chat_id: int, message_id: int, tag: str) -> str:
    return f"{chat_id}:{message_id}:{tag}"


def setting_hlc_key(key: str) -> str:
    return f"{_SETTING_HLC_PREFIX}{key}"


def _serialize_synced_setting(key: str, value: Any) -> str:
    if key == "hidden_channels":
        return json.dumps(sorted({int(v) for v in value}))
    if key == "channel_order":
        return json.dumps(list(dict.fromkeys(int(v) for v in value)))
    if key == "channel_colors":
        return json.dumps({str(int(k)): str(v).lower() for k, v in value.items()})
    raise ValueError(f"Unsupported synced setting key: {key!r}")


def _parse_color_map_setting(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(k, bool):
            continue
        try:
            norm_k = str(int(k))
        except (ValueError, TypeError):
            continue
        if isinstance(v, str) and _COLOR_RE.fullmatch(v):
            out[norm_k] = v.lower()
    return out


def _parse_synced_setting(key: str, raw: str | None) -> Any:
    if key == "channel_colors":
        return _parse_color_map_setting(raw)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    ids: list[int] = []
    for item in data:
        if isinstance(item, bool):
            continue
        try:
            ids.append(int(item))
        except (ValueError, TypeError):
            continue
    return sorted(set(ids)) if key == "hidden_channels" else list(dict.fromkeys(ids))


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


async def advance_hlc_batch(
    session: AsyncSession, count: int, *, now_ms: int | None = None
) -> list[str]:
    """Mint ``count`` strictly increasing local HLC stamps with one DB read/write."""
    if count <= 0:
        return []
    settings = SettingRepo(session)
    loaded = await settings.get_many((DEVICE_ID_KEY, HLC_KEY))
    dev_row = loaded.get(DEVICE_ID_KEY)
    if dev_row is not None and dev_row.value:
        device_id = dev_row.value
    else:
        device_id = uuid.uuid4().hex[:12]
        await settings.set_loaded(loaded, DEVICE_ID_KEY, device_id)
    hlc_row = loaded.get(HLC_KEY)
    last = hlc_row.value if hlc_row is not None else None
    wall = _now_ms() if now_ms is None else now_ms
    stamps: list[str] = []
    for _ in range(count):
        last = sync_clock.tick(last, wall, device_id)
        stamps.append(last)
    await settings.set_loaded(loaded, HLC_KEY, stamps[-1])
    return stamps


async def advance_hlc(session: AsyncSession, *, now_ms: int | None = None) -> str:
    """Stamp a fresh local event and persist the advanced clock."""
    return (await advance_hlc_batch(session, 1, now_ms=now_ms))[0]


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


async def record_folder_upserts(
    session: AsyncSession,
    folders: Sequence[VirtualFolder],
    *,
    parent_uid_by_id: dict[int, str | None] | None = None,
    hlcs: Sequence[str] | None = None,
) -> list[str]:
    """Batch-queue ``upsert_folder`` ops with a single HLC persist and insert."""
    if not folders:
        return []
    repo = VirtualFolderRepo(session)
    uid_map: dict[int, str | None] = dict(parent_uid_by_id or {})
    missing_parents = [
        f.parent_id for f in folders if f.parent_id is not None and f.parent_id not in uid_map
    ]
    if missing_parents:
        for parent in await repo.list_by_ids(missing_parents):
            uid_map[parent.id] = parent.uid
    resolved_hlcs = (
        list(hlcs) if hlcs is not None else await advance_hlc_batch(session, len(folders))
    )
    ops: list[tuple[str, str, str, str]] = []
    for folder, hlc in zip(folders, resolved_hlcs, strict=True):
        if folder.last_hlc != hlc:
            folder.last_hlc = hlc
        parent_uid = uid_map.get(folder.parent_id) if folder.parent_id is not None else None
        payload = json.dumps(
            {
                "uid": folder.uid,
                "parent_uid": parent_uid,
                "name": folder.name,
                "sort_order": folder.sort_order,
                "icon": folder.icon,
                "color": folder.color,
                "upload_chat_id": folder.upload_chat_id,
            }
        )
        ops.append((uuid.uuid4().hex, hlc, OP_UPSERT_FOLDER, payload))
    await SyncOpRepo(session).append_many(ops)
    return resolved_hlcs


async def record_folder_upsert_by_id(session: AsyncSession, folder_id: int) -> None:
    """Re-read a folder and queue an ``upsert_folder`` (for repo-level updates)."""
    folder = await VirtualFolderRepo(session).get(folder_id)
    if folder is not None:
        await record_folder_upsert(session, folder)


async def record_folder_deletes(session: AsyncSession, uids: list[str]) -> None:
    if not uids:
        return
    hlcs = await advance_hlc_batch(session, len(uids))
    tombstones = [("folder", uid, hlc) for uid, hlc in zip(uids, hlcs, strict=True)]
    ops = [
        (uuid.uuid4().hex, hlc, OP_DELETE_FOLDER, json.dumps({"uid": uid}))
        for uid, hlc in zip(uids, hlcs, strict=True)
    ]
    await SyncTombstoneRepo(session).upsert_many(tombstones)
    await SyncOpRepo(session).append_many(ops)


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


async def record_links_with_hlcs(
    session: AsyncSession, entries: Sequence[tuple[str, int, int, str]]
) -> None:
    """Batch-append ``link_item`` ops whose HLCs were pre-stamped on FolderItem rows."""
    if not entries:
        return
    ops = [
        (
            uuid.uuid4().hex,
            hlc,
            OP_LINK_ITEM,
            json.dumps({"folder_uid": folder_uid, "chat_id": chat_id, "message_id": message_id}),
        )
        for folder_uid, chat_id, message_id, hlc in entries
    ]
    await SyncOpRepo(session).append_many(ops)


async def record_unlink(
    session: AsyncSession, folder_uid: str, chat_id: int, message_id: int
) -> None:
    await record_unlinks(session, [(folder_uid, chat_id, message_id)])


async def record_unlinks(session: AsyncSession, refs: Sequence[tuple[str, int, int]]) -> None:
    if not refs:
        return
    hlcs = await advance_hlc_batch(session, len(refs))
    tombstones = [
        ("item", _item_ref(folder_uid, chat_id, message_id), hlc)
        for (folder_uid, chat_id, message_id), hlc in zip(refs, hlcs, strict=True)
    ]
    ops = [
        (
            uuid.uuid4().hex,
            hlc,
            OP_UNLINK_ITEM,
            json.dumps({"folder_uid": folder_uid, "chat_id": chat_id, "message_id": message_id}),
        )
        for (folder_uid, chat_id, message_id), hlc in zip(refs, hlcs, strict=True)
    ]
    await SyncTombstoneRepo(session).upsert_many(tombstones)
    await SyncOpRepo(session).append_many(ops)


async def record_setting_upsert(session: AsyncSession, key: str, value: Any) -> str:
    """Stamp and queue an ``upsert_setting`` op for a portable preference."""
    if key not in SYNCED_SETTING_KEYS:
        raise ValueError(f"Unsupported synced setting key: {key!r}")
    normalized = json.loads(_serialize_synced_setting(key, value))
    hlc = await advance_hlc(session)
    await SettingRepo(session).set(setting_hlc_key(key), hlc)
    await _append(session, OP_UPSERT_SETTING, hlc, {"key": key, "value": normalized})
    return hlc


async def record_add_tags_with_hlcs(
    session: AsyncSession, entries: Sequence[tuple[int, int, str, str]]
) -> None:
    if not entries:
        return
    ops = [
        (
            uuid.uuid4().hex,
            hlc,
            OP_ADD_TAG,
            json.dumps({"chat_id": chat_id, "message_id": message_id, "tag": tag}),
        )
        for chat_id, message_id, tag, hlc in entries
    ]
    await SyncOpRepo(session).append_many(ops)


async def record_remove_tags(
    session: AsyncSession, triples: Sequence[tuple[int, int, str]]
) -> None:
    if not triples:
        return
    hlcs = await advance_hlc_batch(session, len(triples))
    tombstones = [
        ("tag", tag_ref(chat_id, message_id, tag), hlc)
        for (chat_id, message_id, tag), hlc in zip(triples, hlcs, strict=True)
    ]
    ops = [
        (
            uuid.uuid4().hex,
            hlc,
            OP_REMOVE_TAG,
            json.dumps({"chat_id": chat_id, "message_id": message_id, "tag": tag}),
        )
        for (chat_id, message_id, tag), hlc in zip(triples, hlcs, strict=True)
    ]
    await SyncTombstoneRepo(session).upsert_many(tombstones)
    await SyncOpRepo(session).append_many(ops)


async def record_smart_view_upsert(
    session: AsyncSession,
    *,
    uid: str,
    name: str,
    query: str,
    kind: str | None,
    min_size: int | None,
    max_size: int | None,
    tags: Sequence[str],
    sort_order: int,
    color: str | None,
    hlc: str | None = None,
) -> str:
    resolved_hlc = hlc if hlc is not None else await advance_hlc(session)
    await _append(
        session,
        OP_UPSERT_SMART_VIEW,
        resolved_hlc,
        {
            "uid": uid,
            "name": name,
            "query": query,
            "kind": kind,
            "min_size": min_size,
            "max_size": max_size,
            "tags": list(tags),
            "sort_order": sort_order,
            "color": color,
        },
    )
    return resolved_hlc


async def record_smart_view_delete(session: AsyncSession, uid: str) -> str:
    hlc = await advance_hlc(session)
    await SyncTombstoneRepo(session).upsert("smart_view", uid, hlc)
    await _append(session, OP_DELETE_SMART_VIEW, hlc, {"uid": uid})
    return hlc


async def count_pending_ops(session: AsyncSession) -> int:
    """Count queued local ops without loading or parsing their JSON payloads."""
    return await SyncOpRepo(session).count_pending()


async def list_pending_ops(session: AsyncSession) -> tuple[list[int], list[dict[str, Any]]]:
    """Return ``(row_ids, ops)`` for everything queued for upload."""
    rows = await SyncOpRepo(session).list_pending()
    ids = [r.id for r in rows]
    ops = [{"t": r.op_type, "hlc": r.hlc, **json.loads(r.payload)} for r in rows]
    return ids, ops


# --------------------------------------------------------------------------- #
# Applying remote ops (merge) — last-writer-wins by hlc.
# --------------------------------------------------------------------------- #


async def _break_cycle_if_needed(
    repo: VirtualFolderRepo,
    existing: VirtualFolder,
    parent_id: int | None,
    incoming_hlc: str,
) -> int | None:
    """Prevent parent_id cycles deterministically across peers using HLC order."""
    if parent_id is None or parent_id == existing.id:
        return None
    chain: list[VirtualFolder] = []
    seen: set[int] = {existing.id}
    cursor = await repo.get(parent_id)
    cycle_found = False
    while cursor is not None:
        if cursor.id == existing.id:
            cycle_found = True
            break
        if cursor.id in seen:
            return None
        seen.add(cursor.id)
        chain.append(cursor)
        if cursor.parent_id is None:
            break
        if cursor.parent_id == existing.id:
            cycle_found = True
            break
        cursor = await repo.get(cursor.parent_id)
    if not cycle_found:
        return parent_id
    incoming_key = (incoming_hlc, existing.uid or "")
    oldest_node: VirtualFolder | None = None
    oldest_key = incoming_key
    for node in chain:
        node_key = (node.last_hlc or "", node.uid or "")
        if node_key < oldest_key:
            oldest_key = node_key
            oldest_node = node
    if oldest_node is None:
        return None
    await repo.set_parent(oldest_node.id, None, oldest_node.sort_order)
    return parent_id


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
    if parent_uid is None or parent_uid == uid:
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
        reparent_orphan = (
            existing.last_hlc == hlc and existing.parent_id is None and parent_id is not None
        )
        if existing.last_hlc is not None and existing.last_hlc >= hlc and not reparent_orphan:
            return False
        parent_id = await _break_cycle_if_needed(repo, existing, parent_id, hlc)
        if reparent_orphan and parent_id is None:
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
    # Promote surviving children to root before deleting so peers converge
    # instead of cascade-deleting concurrently created/edited subfolders.
    for child in await repo.list_children(existing.id):
        child_grave = await tomb.get("folder", child.uid) if child.uid else None
        child_alive = child_grave is None or (
            child.last_hlc is not None and child.last_hlc > child_grave.hlc
        )
        if child_alive:
            await repo.set_parent(child.id, None, child.sort_order)
    await repo.delete(existing.id)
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


async def _apply_setting_upsert(settings: SettingRepo, op: dict[str, Any]) -> bool:
    key = op["key"]
    if key not in SYNCED_SETTING_KEYS:
        return False
    hlc = op["hlc"]
    hlc_key = setting_hlc_key(key)
    existing_hlc = await settings.get(hlc_key)
    if existing_hlc is not None and existing_hlc >= hlc:
        return False
    await settings.set(key, _serialize_synced_setting(key, op["value"]))
    await settings.set(hlc_key, hlc)
    return True


async def _apply_add_tag(
    tag_repo: ItemTagRepo, tomb: SyncTombstoneRepo, op: dict[str, Any]
) -> bool:
    chat_id = int(op["chat_id"])
    message_id = int(op["message_id"])
    tag = str(op["tag"])
    hlc = op["hlc"]
    ref = tag_ref(chat_id, message_id, tag)
    grave = await tomb.get("tag", ref)
    if grave is not None and grave.hlc >= hlc:
        return False
    existing = await tag_repo.get_by_ref(chat_id, message_id, tag)
    if existing is not None:
        if existing.last_hlc is not None and existing.last_hlc >= hlc:
            return False
        await tag_repo.set_last_hlc(existing.id, hlc)
    else:
        await tag_repo.add_many([(chat_id, message_id, tag, hlc)])
    if grave is not None:
        await tomb.delete("tag", ref)
    return True


async def _apply_remove_tag(
    tag_repo: ItemTagRepo, tomb: SyncTombstoneRepo, op: dict[str, Any]
) -> bool:
    chat_id = int(op["chat_id"])
    message_id = int(op["message_id"])
    tag = str(op["tag"])
    hlc = op["hlc"]
    ref = tag_ref(chat_id, message_id, tag)
    await tomb.upsert("tag", ref, hlc)
    existing = await tag_repo.get_by_ref(chat_id, message_id, tag)
    if existing is None:
        return False
    if existing.last_hlc is not None and existing.last_hlc > hlc:
        return False
    await tag_repo.remove_triples([(chat_id, message_id, tag)])
    return True


async def _apply_upsert_smart_view(
    sv_repo: SmartViewRepo, tomb: SyncTombstoneRepo, op: dict[str, Any]
) -> bool:
    uid = op["uid"]
    hlc = op["hlc"]
    grave = await tomb.get("smart_view", uid)
    if grave is not None and grave.hlc >= hlc:
        return False
    tags_json = json.dumps(list(dict.fromkeys(op.get("tags") or [])))
    clean_name = str(op["name"]).strip()
    raw_color = op.get("color")
    clean_color = raw_color.lower() if isinstance(raw_color, str) else None
    existing = await sv_repo.get_by_uid(uid)
    if existing is None:
        await sv_repo.create(
            uid=uid,
            name=clean_name,
            query=op.get("query") or "",
            kind=op.get("kind"),
            min_size=op.get("min_size"),
            max_size=op.get("max_size"),
            tags_json=tags_json,
            sort_order=op.get("sort_order", 0),
            color=clean_color,
            last_hlc=hlc,
        )
    else:
        if existing.last_hlc is not None and existing.last_hlc >= hlc:
            return False
        await sv_repo.update_synced(
            existing.id,
            name=clean_name,
            query=op.get("query") or "",
            kind=op.get("kind"),
            min_size=op.get("min_size"),
            max_size=op.get("max_size"),
            tags_json=tags_json,
            sort_order=op.get("sort_order", 0),
            color=clean_color,
            last_hlc=hlc,
        )
    if grave is not None:
        await tomb.delete("smart_view", uid)
    return True


async def _apply_delete_smart_view(
    sv_repo: SmartViewRepo, tomb: SyncTombstoneRepo, op: dict[str, Any]
) -> bool:
    uid = op["uid"]
    hlc = op["hlc"]
    await tomb.upsert("smart_view", uid, hlc)
    existing = await sv_repo.get_by_uid(uid)
    if existing is None:
        return False
    if existing.last_hlc is not None and existing.last_hlc > hlc:
        return False
    await sv_repo.delete(existing.id)
    return True


async def apply_remote_ops(session: AsyncSession, ops: list[dict[str, Any]]) -> int:
    """Merge a batch of remote ops into the live tables. Returns ops applied.

    Folder ops run first (a fixpoint loop resolves parents that arrive before
    their children), then item, setting, tag, and smart-view ops. All in hlc
    order so LWW is deterministic.
    """
    repo = VirtualFolderRepo(session)
    items = FolderItemRepo(session)
    tomb = SyncTombstoneRepo(session)
    settings = SettingRepo(session)
    tag_repo = ItemTagRepo(session)
    sv_repo = SmartViewRepo(session)

    folder_ops = sorted(
        (o for o in ops if o["t"] in (OP_UPSERT_FOLDER, OP_DELETE_FOLDER)),
        key=lambda o: o["hlc"],
    )
    item_ops = sorted(
        (o for o in ops if o["t"] in (OP_LINK_ITEM, OP_UNLINK_ITEM)),
        key=lambda o: o["hlc"],
    )
    setting_ops = sorted(
        (o for o in ops if o["t"] == OP_UPSERT_SETTING),
        key=lambda o: o["hlc"],
    )
    tag_ops = sorted(
        (o for o in ops if o["t"] in (OP_ADD_TAG, OP_REMOVE_TAG)),
        key=lambda o: o["hlc"],
    )
    sv_ops = sorted(
        (o for o in ops if o["t"] in (OP_UPSERT_SMART_VIEW, OP_DELETE_SMART_VIEW)),
        key=lambda o: o["hlc"],
    )

    applied = await _apply_folder_ops(repo, tomb, folder_ops)
    for op in item_ops:
        if op["t"] == OP_LINK_ITEM:
            applied += int(bool(await _apply_link(repo, items, tomb, op)))
        else:
            applied += int(bool(await _apply_unlink(repo, items, tomb, op)))
    for op in setting_ops:
        applied += int(bool(await _apply_setting_upsert(settings, op)))
    for op in tag_ops:
        if op["t"] == OP_ADD_TAG:
            applied += int(bool(await _apply_add_tag(tag_repo, tomb, op)))
        else:
            applied += int(bool(await _apply_remove_tag(tag_repo, tomb, op)))
    for op in sv_ops:
        if op["t"] == OP_UPSERT_SMART_VIEW:
            applied += int(bool(await _apply_upsert_smart_view(sv_repo, tomb, op)))
        else:
            applied += int(bool(await _apply_delete_smart_view(sv_repo, tomb, op)))
    return applied


# --------------------------------------------------------------------------- #
# Snapshots (compaction + epoch reset).
# --------------------------------------------------------------------------- #


async def _snapshot_setting_ops(session: AsyncSession) -> list[dict[str, Any]]:
    settings = SettingRepo(session)
    keys = sorted(SYNCED_SETTING_KEYS)
    all_keys = [*keys, *(setting_hlc_key(k) for k in keys)]
    loaded = await settings.get_many(all_keys)
    entries: list[tuple[str, Any, str | None]] = []
    for key in keys:
        raw_row = loaded.get(key)
        hlc_row = loaded.get(setting_hlc_key(key))
        raw = raw_row.value if raw_row is not None else None
        stored_hlc = hlc_row.value if hlc_row is not None else None
        if raw is None and stored_hlc is None:
            continue
        entries.append((key, _parse_synced_setting(key, raw), stored_hlc))
    missing = sum(1 for _, _, hlc in entries if not hlc)
    hlc_iter = iter(await advance_hlc_batch(session, missing)) if missing else None
    ops: list[dict[str, Any]] = []
    for key, value, stored_hlc in entries:
        if stored_hlc:
            hlc = stored_hlc
        else:
            assert hlc_iter is not None
            hlc = next(hlc_iter)
            await settings.set_loaded(loaded, setting_hlc_key(key), hlc)
        ops.append({"t": OP_UPSERT_SETTING, "hlc": hlc, "key": key, "value": value})
    return ops


async def _snapshot_tag_and_view_ops(session: AsyncSession) -> list[dict[str, Any]]:
    all_tags = list(await ItemTagRepo(session).list_all())
    all_views = list(await SmartViewRepo(session).list_all())
    missing = sum(1 for t in all_tags if not t.last_hlc) + sum(
        1 for sv in all_views if not sv.last_hlc
    )
    hlc_iter = iter(await advance_hlc_batch(session, missing)) if missing else None
    ops: list[dict[str, Any]] = []
    for tag_row in all_tags:
        if tag_row.last_hlc:
            hlc = tag_row.last_hlc
        else:
            assert hlc_iter is not None
            hlc = next(hlc_iter)
            tag_row.last_hlc = hlc
        ops.append(
            {
                "t": OP_ADD_TAG,
                "hlc": hlc,
                "chat_id": tag_row.chat_id,
                "message_id": tag_row.message_id,
                "tag": tag_row.tag,
            }
        )
    for sv in all_views:
        if sv.last_hlc:
            hlc = sv.last_hlc
        else:
            assert hlc_iter is not None
            hlc = next(hlc_iter)
            sv.last_hlc = hlc
        parsed_tags: list[str] = []
        try:
            raw_tags = json.loads(sv.tags_json or "[]")
            if isinstance(raw_tags, list):
                for item in raw_tags:
                    if isinstance(item, str):
                        try:
                            parsed_tags.append(normalize_tag(item))
                        except ValueError:
                            continue
                parsed_tags = list(dict.fromkeys(parsed_tags))
        except (ValueError, TypeError):
            parsed_tags = []
        sv_color = (
            sv.color.lower()
            if isinstance(sv.color, str) and _COLOR_RE.fullmatch(sv.color)
            else None
        )
        ops.append(
            {
                "t": OP_UPSERT_SMART_VIEW,
                "hlc": hlc,
                "uid": sv.uid,
                "name": sv.name,
                "query": sv.query,
                "kind": sv.kind,
                "min_size": sv.min_size,
                "max_size": sv.max_size,
                "tags": parsed_tags,
                "sort_order": sv.sort_order,
                "color": sv_color,
            }
        )
    if missing:
        await session.flush()
    return ops


async def build_snapshot_ops(session: AsyncSession) -> list[dict[str, Any]]:
    """Express the whole live tree as a self-contained op set (for a snapshot
    segment). Each op reuses the row's own ``last_hlc`` so LWW stays correct;
    rows never synced get a fresh stamp persisted to DB so later snapshots do
    not mint newer HLCs and resurrect deleted rows."""
    repo = VirtualFolderRepo(session)
    items = FolderItemRepo(session)
    folders = list(await repo.list_all())
    all_items = list(await items.list_all())
    by_id = {f.id: f for f in folders}
    items_by_folder: dict[int, list[FolderItem]] = {}
    for item in all_items:
        items_by_folder.setdefault(item.folder_id, []).append(item)

    missing_folders = sum(1 for f in folders if not f.last_hlc)
    missing_items = sum(
        1 for f in folders for it in items_by_folder.get(f.id, ()) if not it.last_hlc
    )
    missing_total = missing_folders + missing_items
    hlc_iter = iter(await advance_hlc_batch(session, missing_total))

    ops: list[dict[str, Any]] = []
    for folder in folders:
        if folder.last_hlc:
            hlc = folder.last_hlc
        else:
            hlc = next(hlc_iter)
            folder.last_hlc = hlc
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
        for item in items_by_folder.get(folder.id, ()):
            if item.last_hlc:
                hlc = item.last_hlc
            else:
                hlc = next(hlc_iter)
                item.last_hlc = hlc
            ops.append(
                {
                    "t": OP_LINK_ITEM,
                    "hlc": hlc,
                    "folder_uid": folder.uid,
                    "chat_id": item.chat_id,
                    "message_id": item.message_id,
                }
            )
    if missing_total:
        await session.flush()

    ops.extend(await _snapshot_setting_ops(session))
    ops.extend(await _snapshot_tag_and_view_ops(session))
    return ops


async def build_snapshot_tombstones(session: AsyncSession) -> list[dict[str, Any]]:
    """Serialize active tombstones for inclusion in compaction snapshots."""
    rows = await SyncTombstoneRepo(session).list_all()
    return [{"kind": r.kind, "ref": r.ref, "hlc": r.hlc} for r in rows]


def tombstones_to_ops(tombstones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert snapshot tombstone entries into delete/unlink ops for LWW merge."""
    ops: list[dict[str, Any]] = []
    for entry in tombstones:
        kind = entry["kind"]
        ref = entry["ref"]
        hlc = entry["hlc"]
        if kind == "folder":
            ops.append({"t": OP_DELETE_FOLDER, "hlc": hlc, "uid": ref})
        elif kind == "item":
            folder_uid, chat_id_s, msg_id_s = ref.split(":", 2)
            ops.append(
                {
                    "t": OP_UNLINK_ITEM,
                    "hlc": hlc,
                    "folder_uid": folder_uid,
                    "chat_id": int(chat_id_s),
                    "message_id": int(msg_id_s),
                }
            )
        elif kind == "tag":
            chat_id_s, msg_id_s, tag = ref.split(":", 2)
            ops.append(
                {
                    "t": OP_REMOVE_TAG,
                    "hlc": hlc,
                    "chat_id": int(chat_id_s),
                    "message_id": int(msg_id_s),
                    "tag": tag,
                }
            )
        elif kind == "smart_view":
            ops.append({"t": OP_DELETE_SMART_VIEW, "hlc": hlc, "uid": ref})
    return ops


async def replace_with_snapshot(
    session: AsyncSession,
    ops: list[dict[str, Any]],
    tombstones: list[dict[str, Any]] | None = None,
) -> None:
    """Discard the local tree + sync bookkeeping and rebuild from a snapshot
    (used when adopting a higher-epoch structure from another machine)."""
    await VirtualFolderRepo(session).delete_all()
    await ItemTagRepo(session).delete_all()
    await SmartViewRepo(session).delete_all()
    tomb = SyncTombstoneRepo(session)
    await tomb.clear()
    await SyncOpRepo(session).clear()
    settings = SettingRepo(session)
    for key in SYNCED_SETTING_KEYS:
        await settings.delete(key)
        await settings.delete(setting_hlc_key(key))
    if tombstones:
        await tomb.upsert_many([(e["kind"], e["ref"], e["hlc"]) for e in tombstones])
    await apply_remote_ops(session, ops)
