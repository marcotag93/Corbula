import { api } from "/scripts/api.js";
import {
  $, state, toast, humanSize, COLOR_SWATCHES, FOLDER_DEFAULT_COLOR,
  topLevelSelectedFolders, isFolderDescendant,
} from "/scripts/core.js";
import {
  openFile,
  openBuiltinViewer,
  isVideoFile,
  download,
  downloadAndReveal,
  playInVlc,
  playInFrame,
  playInMpv,
  playInIina,
  resolveVideoPlayer,
  downloadFolderItems,
} from "/scripts/viewer.js";
import {
  recordLinkHistory,
  pushHistory,
  clearHistory,
  buildSnapshotIdMap,
  remapHistoryIds,
  remapSnapshot,
} from "/scripts/history.js";
import {
  renderView, paintItems, refreshHomeIfOpen, refreshSearchIfOpen,
  foldersForSearchItem, openItemInFolder, searchParamsFromFilters,
  clearContentSelection, notifySelectionChanged,
} from "/scripts/content.js";
import {
  setChannelColor, unhideChannel, showAllChannels, hideChannel,
  setFolderColor, setFoldersColor, loadFolders, loadTagsAndSmartViews,
  clearSidebarSelection, expandFolder,
} from "/scripts/sidebar.js";
import { renderPathbar, navigate } from "/scripts/navigation.js";
import { openModal } from "/scripts/modal.js";
import {
  registerUploadController,
  unregisterUploadController,
  notifyTransferActivity,
} from "/scripts/transfers.js";
import { scheduleSyncStatusRefresh } from "/scripts/sync.js";

/* -------- Context menus -------- */
export function bindContextMenu() {
  document.addEventListener("scroll", hideContextMenu, true);
  window.addEventListener("resize", hideContextMenu);
  for (const sel of ["#view", "#empty"]) {
    $(sel).addEventListener("contextmenu", onContentContext);
  }
}

function onContentContext(ev) {
  if (ev.target.closest(".item")) return;
  if (!state.view || state.view.kind !== "folder") return;
  const folder = state.folders.find((f) => f.id === state.view.id);
  if (folder) showFolderContext(ev, folder);
}

export function buildSearchJumpMenuItem(msg) {
  const folders = foldersForSearchItem(msg);
  if (!folders.length) return null;
  if (folders.length === 1) {
    return {
      label: `Show in “${folders[0].name}”`,
      action: () => openItemInFolder(folders[0], msg),
    };
  }
  return {
    label: "Show in folder",
    submenu: () =>
      folders.map((f) => ({
        label: f.name,
        action: () => openItemInFolder(f, msg),
      })),
  };
}

export function showFolderJumpMenu(ev, msg, folders) {
  ev.preventDefault();
  ev.stopPropagation();
  if (!folders || !folders.length) return;
  let x = ev.clientX;
  let y = ev.clientY;
  if (x === 0 && y === 0 && ev.currentTarget?.getBoundingClientRect) {
    const rect = ev.currentTarget.getBoundingClientRect();
    x = rect.left;
    y = rect.bottom + 2;
  }
  openContextMenu(
    x,
    y,
    folders.map((f) => ({ label: f.name, action: () => openItemInFolder(f, msg) })),
  );
}

export function showItemContext(ev, msg, source) {
  ev.preventDefault();
  // A multi-selection that includes the clicked item gets the bulk menu.
  const key = `${msg.chat_id}:${msg.message_id}`;
  if (state.selection.has(key)) {
    if (state.selectedFolders.size > 0) return showMixedSelectionContext(ev, source);
    if (state.selection.size > 1) return showSelectionContext(ev, source);
  }
  const items = [
    { label: "Open", action: () => openFile(msg) },
  ];
  if (source === "search") {
    const jump = buildSearchJumpMenuItem(msg);
    if (jump) items.push(jump);
  }
  if (isVideoFile(msg.mime_type || "", (msg.file_name || "").toLowerCase())) {
    if (resolveVideoPlayer(state.preferredPlayer, state.externalPlayers) !== "builtin") {
      items.push({ label: "Open in Built-in player", action: () => openBuiltinViewer(msg) });
    }
    items.push({ label: "Open in VLC", action: () => playInVlc(msg) });
    if (state.externalPlayers?.frame) {
      items.push({ label: "Open in Frame Player", action: () => playInFrame(msg) });
    }
    if (state.externalPlayers?.mpv) {
      items.push({ label: "Open in mpv", action: () => playInMpv(msg) });
    }
    if (state.externalPlayers?.iina) {
      items.push({ label: "Open in IINA", action: () => playInIina(msg) });
    }
  }
  items.push(
    { label: "Copy", action: () => setClipboard("copy", [msg], null) },
    {
      label: "Cut",
      action: () => setClipboard("cut", [msg], source === "folder" ? state.view.id : null),
    },
    { label: "Download", action: () => download(msg) },
    { label: "Download & show in folder", action: () => downloadAndReveal(msg) },
    { label: "Tags", submenu: () => tagsSubmenuItems([msg]) },
    { label: "Add to bookmark", submenu: () => bookmarkSubmenuItems(msg, "add") },
  );
  if (source === "folder") {
    items.push({
      label: "Move to bookmark",
      submenu: () => bookmarkSubmenuItems(msg, "move", state.view.id),
    });
    items.push({
      label: "Remove from bookmark",
      destructive: true,
      action: () => removeFromFolder(msg),
    });
  }
  openContextMenu(ev.clientX, ev.clientY, items);
}

const MAX_BULK_ITEMS = 2000;

function chunkItems(items, size = MAX_BULK_ITEMS) {
  const out = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

function bookmarkSubmenuItems(msg, mode, currentFolderId = null) {
  const targets = state.folders.filter((f) => f.id !== currentFolderId);
  if (!targets.length) {
    return [{ label: "No bookmark folders", disabled: true }];
  }
  return targets.map((f) => ({
    label: f.name,
    action: async () => {
      try {
        const changes = [];
        if (mode === "move" && currentFolderId != null) {
          const res = await api.folders.bulkMove(currentFolderId, f.id, [
            { chat_id: msg.chat_id, message_id: msg.message_id },
          ]);
          for (const it of res?.linked || []) {
            changes.push({ op: "link", folderId: f.id, chatId: it.chat_id, messageId: it.message_id });
          }
          for (const it of res?.unlinked || []) {
            changes.push({
              op: "unlink",
              folderId: currentFolderId,
              chatId: it.chat_id,
              messageId: it.message_id,
            });
          }
          if (!changes.length) return;
          await renderView();
        } else {
          await api.folders.addItem(f.id, msg.chat_id, msg.message_id);
          changes.push({ op: "link", folderId: f.id, chatId: msg.chat_id, messageId: msg.message_id });
        }
        recordLinkHistory(mode === "move" ? `Move to “${f.name}”` : `Add to “${f.name}”`, changes);
        refreshHomeIfOpen();
        refreshSearchIfOpen();
        toast(mode === "move" ? `Moved to “${f.name}”` : `Added to “${f.name}”`);
      } catch (e) {
        toast(e.message);
      }
    },
  }));
}

/* -------- Bulk selection actions -------- */
function selectedMessages() {
  const keys = state.selection;
  return state.items.filter((m) => keys.has(`${m.chat_id}:${m.message_id}`));
}

function selectedFoldersFor(surface = "content") {
  const ids = surface === "sidebar" ? state.sidebarSelectedFolders : state.selectedFolders;
  if (!ids || ids.size === 0) return [];
  const byId = new Map(state.folders.map((f) => [f.id, f]));
  const out = [];
  for (const id of ids) {
    const f = byId.get(id);
    if (f) out.push(f);
  }
  return out;
}

export function showFolderTileContext(ev, folder, source) {
  ev.preventDefault();
  ev.stopPropagation();
  if (state.selectedFolders.has(folder.id) && state.selectedFolders.size + state.selection.size > 1) {
    if (state.selection.size > 0) return showMixedSelectionContext(ev, source);
    return showFolderSelectionContext(ev, selectedFoldersFor("content"), { surface: "content" });
  }
  return showFolderContext(ev, folder);
}

export function showSidebarFolderContext(ev, folder) {
  ev.preventDefault();
  ev.stopPropagation();
  if (state.sidebarSelectedFolders.size > 1 && state.sidebarSelectedFolders.has(folder.id)) {
    return showFolderSelectionContext(ev, selectedFoldersFor("sidebar"), { surface: "sidebar" });
  }
  return showFolderContext(ev, folder);
}

function folderMoveTargetsSubmenu(topIds, { surface, excludeFolderId = null } = {}) {
  const byId = new Map(state.folders.map((f) => [f.id, f]));
  const opts = [];
  if (topIds.some((id) => byId.get(id)?.parent_id != null)) {
    opts.push({
      label: "Root (top level)",
      action: () => moveFoldersTo(topIds, null, { surface }),
    });
  }
  const targets = state.folders.filter(
    (f) =>
      f.id !== excludeFolderId &&
      !topIds.some((srcId) => isFolderDescendant(f.id, srcId)) &&
      topIds.some((srcId) => (byId.get(srcId)?.parent_id ?? null) !== f.id),
  );
  for (const f of targets) {
    opts.push({
      label: f.name,
      action: () => moveFoldersTo(topIds, f.id, { surface }),
    });
  }
  if (!opts.length) return [{ label: "No destination folders", disabled: true }];
  return opts;
}

function showFolderSelectionContext(ev, folders, { surface = "content" } = {}) {
  const n = folders.length;
  if (!n) return;
  const topIds = topLevelSelectedFolders(folders.map((f) => f.id));
  openContextMenu(ev.clientX, ev.clientY, [
    {
      label: `Move ${n} folders to`,
      submenu: () => folderMoveTargetsSubmenu(topIds, { surface }),
    },
    {
      label: `Color ${n} folders`,
      submenu: () =>
        colorSubmenuItems(
          () => null,
          (c) => setFoldersColor(folders, c),
        ),
    },
    {
      label: `Delete ${n} folders…`,
      destructive: true,
      action: () => deleteSelectedFolders({ surface }),
    },
  ]);
}

function mixedMoveSubmenu(msgs, topFolderIds, currentFolderId) {
  const targets = state.folders.filter(
    (f) =>
      f.id !== currentFolderId &&
      !topFolderIds.some((srcId) => isFolderDescendant(f.id, srcId)),
  );
  if (!targets.length) {
    return [{ label: "No bookmark folders", disabled: true }];
  }
  return targets.map((f) => ({
    label: f.name,
    action: async () => {
      if (topFolderIds.length) await moveFoldersTo(topFolderIds, f.id, { surface: "content" });
      if (msgs.length) await bulkLinkToFolder(msgs, f, "move", currentFolderId);
    },
  }));
}

function showMixedSelectionContext(ev, source) {
  const msgs = selectedMessages();
  const folders = selectedFoldersFor("content");
  if (!folders.length) return showSelectionContext(ev, source);
  const topFolderIds = topLevelSelectedFolders(folders.map((f) => f.id));
  const total = msgs.length + folders.length;
  const items = [];
  if (source === "folder") {
    items.push({
      label: `Move ${total} items to bookmark`,
      submenu: () => mixedMoveSubmenu(msgs, topFolderIds, state.view.id),
    });
  }
  if (msgs.length) {
    const fLabel = `${msgs.length} file${msgs.length === 1 ? "" : "s"}`;
    items.push(
      { label: `Download ${fLabel}`, action: () => bulkDownload(msgs) },
      { label: `Copy ${fLabel}`, action: () => setClipboard("copy", msgs, null) },
      {
        label: `Cut ${fLabel}`,
        action: () => setClipboard("cut", msgs, source === "folder" ? state.view.id : null),
      },
      { label: `Add ${fLabel} to bookmark`, submenu: () => bulkBookmarkSubmenu(msgs, "add") },
      { label: `Tag ${fLabel}`, submenu: () => tagsSubmenuItems(msgs) },
    );
    if (source === "folder") {
      items.push({
        label: `Remove ${fLabel} from bookmark`,
        destructive: true,
        action: () => removeSelectedFromFolder(),
      });
    }
  }
  const dLabel = `${folders.length} folder${folders.length === 1 ? "" : "s"}`;
  items.push({
    label: `Delete ${dLabel}…`,
    destructive: true,
    action: () => deleteSelectedFolders({ surface: "content" }),
  });
  openContextMenu(ev.clientX, ev.clientY, items);
}

export async function moveFoldersTo(folderIds, destParentId, { surface = null } = {}) {
  const byId = new Map(state.folders.map((f) => [f.id, f]));
  const topIds = topLevelSelectedFolders(folderIds).filter((id) => {
    const src = byId.get(id);
    if (!src) return false;
    if (destParentId != null && isFolderDescendant(destParentId, id)) return false;
    return (src.parent_id ?? null) !== (destParentId ?? null);
  });
  if (!topIds.length) return 0;

  let destRef = destParentId ?? null;
  let moves = topIds.map((id) => {
    const src = byId.get(id);
    return { id, oldParent: src.parent_id ?? null, oldSort: src.sort_order ?? 0 };
  });
  const applied = [];
  try {
    for (const m of moves) {
      await api.folders.move(m.id, destRef);
      applied.push(m);
    }
  } catch (e) {
    toast(`Move failed: ${e.message}`);
  }
  if (!applied.length) return 0;
  moves = applied;
  const remapId = (map, id) => (id == null ? id : (map.get(id) ?? id));
  pushHistory(
    moves.length === 1 ? "Move folder" : `Move ${moves.length} folders`,
    async () => {
      for (let i = moves.length - 1; i >= 0; i--) {
        const m = moves[i];
        await api.folders.move(m.id, m.oldParent, m.oldSort);
      }
    },
    async () => {
      for (const m of moves) await api.folders.move(m.id, destRef);
    },
    (map) => {
      destRef = remapId(map, destRef);
      moves = moves.map((m) => ({
        ...m,
        id: remapId(map, m.id),
        oldParent: remapId(map, m.oldParent),
      }));
    },
  );
  if (surface === "sidebar") {
    clearSidebarSelection({ notify: false });
  } else if (surface === "content") {
    state.selectedFolders.clear();
    if (state.selection.size === 0) state.selectionAnchor = null;
  } else {
    clearSidebarSelection({ notify: false });
    state.selectedFolders.clear();
    if (state.selection.size === 0) state.selectionAnchor = null;
  }
  notifySelectionChanged();
  scheduleSyncStatusRefresh();
  await loadFolders();
  refreshSearchIfOpen();
  const dest = destRef != null ? state.folders.find((f) => f.id === destRef) : null;
  toast(
    dest
      ? `Moved ${moves.length} folder${moves.length === 1 ? "" : "s"} to “${dest.name}”`
      : `Moved ${moves.length} folder${moves.length === 1 ? "" : "s"} to root`,
  );
  return moves.length;
}

export async function deleteSelectedFolders({ surface = "content", alsoUnlinkFiles = false } = {}) {
  const rawFolders = selectedFoldersFor(surface);
  const topIds = topLevelSelectedFolders(rawFolders.map((f) => f.id));
  const byId = new Map(state.folders.map((f) => [f.id, f]));
  const targets = topIds.map((id) => byId.get(id)).filter(Boolean);
  const filesToUnlink =
    alsoUnlinkFiles && surface === "content" && state.view?.kind === "folder"
      ? selectedMessages()
      : [];
  if (!targets.length) return;
  if (targets.length === 1 && !filesToUnlink.length) {
    return deleteFolder(targets[0]);
  }
  const fCount = filesToUnlink.length;
  const dCount = targets.length;
  const title = fCount
    ? `Remove ${fCount} file${fCount === 1 ? "" : "s"} & delete ${dCount} folder${dCount === 1 ? "" : "s"}?`
    : `Delete ${dCount} folders?`;
  const folderIdForFiles = state.view?.kind === "folder" ? state.view.id : null;
  openModal({
    title,
    description:
      "The Telegram messages are not affected — only these bookmark folders and links are removed.",
    label: "",
    value: targets.map((f) => f.name).join(", "),
    readonly: true,
    confirmLabel: "Delete",
    destructive: true,
    onConfirm: async () => {
      try {
        let snapshots = [];
        const deletedIds = new Set();
        for (const folder of targets) {
          const snap = await api.folders.snapshot(folder.id);
          for (const sf of snap.folders || []) deletedIds.add(sf.id);
          deletedIds.add(folder.id);
          snapshots.push(snap);
        }
        for (const folder of targets) {
          await api.folders.delete(folder.id);
        }
        let unlinkedFolderId = folderIdForFiles;
        const unlinkedRefs = [];
        if (filesToUnlink.length && unlinkedFolderId != null && !deletedIds.has(unlinkedFolderId)) {
          const refs = filesToUnlink.map((m) => ({
            chat_id: m.chat_id,
            message_id: m.message_id,
          }));
          for (const chunk of chunkItems(refs)) {
            const res = await api.folders.bulkUnlink(unlinkedFolderId, chunk);
            for (const it of res?.affected || []) {
              unlinkedRefs.push({ chat_id: it.chat_id, message_id: it.message_id });
            }
          }
        }
        pushHistory(
          fCount
            ? `Remove ${fCount} files & delete ${dCount} folders`
            : `Delete ${dCount} folders`,
          async () => {
            const merged = new Map();
            const restored = [];
            for (const prev of snapshots) {
              const next = await api.folders.restore(prev);
              const part = buildSnapshotIdMap(prev, next);
              for (const [k, v] of part) merged.set(k, v);
              restored.push(next);
            }
            snapshots = restored;
            if (merged.size) remapHistoryIds(merged);
            if (unlinkedRefs.length && unlinkedFolderId != null) {
              for (const chunk of chunkItems(unlinkedRefs)) {
                await api.folders.bulkLink(unlinkedFolderId, chunk);
              }
            }
          },
          async () => {
            for (const snap of snapshots) await api.folders.delete(snap.root_id);
            if (unlinkedRefs.length && unlinkedFolderId != null) {
              for (const chunk of chunkItems(unlinkedRefs)) {
                await api.folders.bulkUnlink(unlinkedFolderId, chunk);
              }
            }
          },
          (m) => {
            snapshots = snapshots.map((s) => remapSnapshot(s, m));
            if (unlinkedFolderId != null) {
              unlinkedFolderId = m.get(unlinkedFolderId) ?? unlinkedFolderId;
            }
          },
        );
        clearSidebarSelection({ notify: false });
        clearContentSelection({ notify: false });
        notifySelectionChanged();
        scheduleSyncStatusRefresh();
        await loadFolders();
        refreshSearchIfOpen();
        if (state.view?.kind === "folder" && deletedIds.has(state.view.id)) {
          navigate({ kind: "place", id: "downloads", title: "Downloads" });
        } else if (state.view?.kind === "folder") {
          await renderView();
        }
        return true;
      } catch (e) {
        toast(`Delete failed: ${e.message}`);
        return false;
      }
    },
  });
}

/* -------- Copy / cut / paste (filesystem-style) -------- */
// Copy keeps the links (paste adds); cut also unlinks from the source folder
// (paste moves). Source folder is null when copying/cutting from a channel.
function setClipboard(mode, msgs, sourceFolderId) {
  if (!msgs.length) return;
  state.clipboard = {
    mode,
    items: msgs.map((m) => ({ chat_id: m.chat_id, message_id: m.message_id })),
    sourceFolderId: sourceFolderId ?? null,
  };
  const n = msgs.length;
  toast(`${mode === "cut" ? "Cut" : "Copied"} ${n} item${n === 1 ? "" : "s"}`);
}

// Ctrl+C / Ctrl+X operate on the current selection; cut only from a folder view.
export function copySelection() {
  setClipboard("copy", selectedMessages(), null);
}

export function cutSelection() {
  if (!state.view || state.view.kind !== "folder") return;
  setClipboard("cut", selectedMessages(), state.view.id);
}

// Paste into a folder: copy adds links, cut moves and is consumed afterwards.
export async function pasteIntoFolder(folderId) {
  const clip = state.clipboard;
  if (!clip || !clip.items.length) return;
  const fromFolderId = clip.mode === "cut" ? clip.sourceFolderId : null;
  await dropItemsOnFolder(clip.items, folderId, fromFolderId);
  if (clip.mode === "cut") state.clipboard = null;
}

function showSelectionContext(ev, source) {
  const msgs = selectedMessages();
  const n = msgs.length;
  const items = [
    { label: `Download ${n} items`, action: () => bulkDownload(msgs) },
    { label: `Copy ${n} items`, action: () => setClipboard("copy", msgs, null) },
    {
      label: `Cut ${n} items`,
      action: () => setClipboard("cut", msgs, source === "folder" ? state.view.id : null),
    },
    { label: `Add ${n} to bookmark`, submenu: () => bulkBookmarkSubmenu(msgs, "add") },
    { label: `Tag ${n} items`, submenu: () => tagsSubmenuItems(msgs) },
  ];
  if (source === "folder") {
    items.push({
      label: `Move ${n} to bookmark`,
      submenu: () => bulkBookmarkSubmenu(msgs, "move", state.view.id),
    });
    items.push({
      label: `Remove ${n} from bookmark`,
      destructive: true,
      action: () => removeSelectedFromFolder(),
    });
  }
  openContextMenu(ev.clientX, ev.clientY, items);
}

function bulkDownload(msgs) {
  downloadFolderItems(msgs, `${msgs.length} items`);
}

function bulkBookmarkSubmenu(msgs, mode, currentFolderId = null) {
  const targets = state.folders.filter((f) => f.id !== currentFolderId);
  if (!targets.length) {
    return [{ label: "No bookmark folders", disabled: true }];
  }
  return targets.map((f) => ({
    label: f.name,
    action: () => bulkLinkToFolder(msgs, f, mode, currentFolderId),
  }));
}

async function bulkLinkToFolder(msgs, folder, mode, currentFolderId) {
  const refs = msgs.map((m) => ({ chat_id: m.chat_id, message_id: m.message_id }));
  if (!refs.length) return;
  const changes = [];
  try {
    for (const chunk of chunkItems(refs)) {
      if (mode === "move" && currentFolderId != null) {
        const res = await api.folders.bulkMove(currentFolderId, folder.id, chunk);
        for (const it of res?.linked || []) {
          changes.push({ op: "link", folderId: folder.id, chatId: it.chat_id, messageId: it.message_id });
        }
        for (const it of res?.unlinked || []) {
          changes.push({ op: "unlink", folderId: currentFolderId, chatId: it.chat_id, messageId: it.message_id });
        }
      } else {
        const res = await api.folders.bulkLink(folder.id, chunk);
        for (const it of res?.affected || []) {
          changes.push({ op: "link", folderId: folder.id, chatId: it.chat_id, messageId: it.message_id });
        }
      }
    }
  } catch (e) {
    toast(e.message);
    return;
  }
  if (!changes.length) return;
  const n =
    mode === "move"
      ? changes.filter((c) => c.op === "unlink").length
      : changes.length;
  recordLinkHistory(
    mode === "move" ? `Move ${n} to “${folder.name}”` : `Add ${n} to “${folder.name}”`,
    changes,
  );
  scheduleSyncStatusRefresh();
  refreshHomeIfOpen();
  if (mode === "move") {
    state.selection.clear();
    state.selectionAnchor = null;
    await renderView();
  } else {
    refreshSearchIfOpen();
  }
  toast(mode === "move" ? `Moved to “${folder.name}”` : `Added to “${folder.name}”`);
}

async function refreshAfterTagMutation() {
  await loadTagsAndSmartViews();
  scheduleSyncStatusRefresh();
  if (state.view && (state.view.kind === "tag" || state.view.kind === "smart")) {
    refreshSearchIfOpen();
  } else if (state.view && state.view.kind !== "place") {
    paintItems();
  } else {
    refreshSearchIfOpen();
  }
}

function tagsSubmenuItems(msgs) {
  const refs = msgs.map((m) => ({ chat_id: m.chat_id, message_id: m.message_id }));
  const entries = (state.tags || []).map((t) => {
    let hasCount = 0;
    for (const m of msgs) {
      const list = state.tagsByItem.get(`${m.chat_id}:${m.message_id}`) || [];
      if (list.includes(t.tag)) hasCount++;
    }
    const allHave = hasCount === msgs.length && msgs.length > 0;
    const prefix = allHave ? "✓ " : hasCount > 0 ? "◐ " : "";
    return {
      label: `${prefix}#${t.tag}`,
      selected: allHave,
      action: async () => {
        try {
          for (const chunk of chunkItems(refs)) {
            if (allHave) await api.tags.remove(chunk, [t.tag]);
            else await api.tags.add(chunk, [t.tag]);
          }
          toast(allHave ? `Removed #${t.tag}` : `Tagged #${t.tag}`);
          await refreshAfterTagMutation();
        } catch (e) {
          toast(`Tag failed: ${e.message}`);
        }
      },
    };
  });
  entries.push({
    label: "+ New tag…",
    action: () => openNewTagModal(refs),
  });
  return entries;
}

function openNewTagModal(refs) {
  openModal({
    title: "Add local tags",
    description: "Comma-separated tags (e.g. 4k, work, to-watch). Stored locally and synced across devices.",
    label: "Tags",
    value: "",
    placeholder: "4k, to-watch",
    confirmLabel: "Add tags",
    onConfirm: async (raw) => {
      const parsed = raw
        .split(",")
        .map((t) => t.trim())
        .filter(Boolean);
      if (!parsed.length) return false;
      try {
        let totalAffected = 0;
        for (const chunk of chunkItems(refs)) {
          const res = await api.tags.add(chunk, parsed);
          totalAffected += Number(res?.affected) || 0;
        }
        await refreshAfterTagMutation();
        toast(
          totalAffected > 0
            ? `Added ${parsed.length} tag${parsed.length === 1 ? "" : "s"}`
            : "Tags already applied",
        );
        return true;
      } catch (e) {
        toast(`Tag failed: ${e.message}`);
        return false;
      }
    },
  });
}

export function openSaveSmartViewModal() {
  const params = searchParamsFromFilters(state.filters);
  const query = state.search.trim();
  const baseTags = params.tags ? [...params.tags] : [];
  if (state.view && state.view.kind === "tag" && state.view.id && !baseTags.includes(state.view.id)) {
    baseTags.unshift(state.view.id);
  }
  const hasAny = !!(
    query || params.kind || params.minSize != null || params.maxSize != null || baseTags.length
  );
  const summaryParts = [];
  if (query) summaryParts.push(`query “${query}”`);
  if (params.kind) summaryParts.push(`type: ${params.kind}`);
  if (params.minSize != null) summaryParts.push(`min ${state.filters.minMB} MB`);
  if (params.maxSize != null) summaryParts.push(`max ${state.filters.maxMB} MB`);
  if (baseTags.length) summaryParts.push(baseTags.map((t) => `#${t}`).join(" "));
  openModal({
    title: "Save Smart View",
    description: hasAny
      ? `Saves live filter (${summaryParts.join(" · ")}) to your sidebar.`
      : "Tip: type a search or pick filters first, or save a view matching all bookmarked media.",
    label: "Smart View name",
    value: query || (baseTags[0] ? `#${baseTags[0]}` : params.kind ? `${params.kind}s` : ""),
    placeholder: "Large videos",
    confirmLabel: "Save",
    onConfirm: async (raw) => {
      const name = raw.trim();
      if (!name) return false;
      try {
        const created = await api.tags.createSmartView({
          name,
          query,
          kind: params.kind || null,
          min_size: params.minSize,
          max_size: params.maxSize,
          tags: baseTags,
        });
        await loadTagsAndSmartViews();
        scheduleSyncStatusRefresh();
        navigate({ kind: "smart", id: created.id, title: created.name });
        toast(`Saved “${created.name}”`);
        return true;
      } catch (e) {
        toast(`Save failed: ${e.message}`);
        return false;
      }
    },
  });
}

export function showSmartViewContext(ev, sv) {
  ev.preventDefault();
  ev.stopPropagation();
  openContextMenu(ev.clientX, ev.clientY, [
    {
      label: "Rename…",
      action: () => {
        openModal({
          title: "Rename Smart View",
          description: "",
          label: "New name",
          value: sv.name,
          confirmLabel: "Rename",
          onConfirm: async (raw) => {
            const name = raw.trim();
            if (!name || name === sv.name) return true;
            try {
              await api.tags.updateSmartView(sv.id, { name });
              await loadTagsAndSmartViews();
              scheduleSyncStatusRefresh();
              if (state.view && state.view.kind === "smart" && state.view.id === sv.id) {
                state.view = { ...state.view, title: name };
                const titleEl = $("#view-title");
                if (titleEl) titleEl.textContent = name;
                renderPathbar();
              }
              return true;
            } catch (e) {
              toast(`Rename failed: ${e.message}`);
              return false;
            }
          },
        });
      },
    },
    {
      label: "Delete",
      destructive: true,
      action: async () => {
        try {
          await api.tags.deleteSmartView(sv.id);
          await loadTagsAndSmartViews();
          scheduleSyncStatusRefresh();
          if (state.view && state.view.kind === "smart" && state.view.id === sv.id) {
            navigate({ kind: "place", id: "home", title: "Home" });
          }
          toast(`Deleted “${sv.name}”`);
        } catch (e) {
          toast(`Delete failed: ${e.message}`);
        }
      },
    },
  ]);
}

export function showChannelContext(ev, dialog, isHidden) {
  ev.preventDefault();
  ev.stopPropagation();
  const colorItem = {
    label: "Color",
    submenu: () =>
      colorSubmenuItems(
        () => state.channelColors.get(dialog.chat_id),
        (c) => setChannelColor(dialog, c),
      ),
  };
  const items = isHidden
    ? [
        colorItem,
        { label: "Unhide channel", action: () => unhideChannel(dialog) },
        { label: "Show all channels", action: () => showAllChannels() },
      ]
    : [colorItem, { label: "Hide channel", action: () => hideChannel(dialog) }];
  openContextMenu(ev.clientX, ev.clientY, items);
}

export function showFolderContext(ev, folder) {
  ev.preventDefault();
  ev.stopPropagation();
  const hasClip = !!(state.clipboard && state.clipboard.items.length);
  openContextMenu(ev.clientX, ev.clientY, [
    { label: "New subfolder…", action: () => newSubfolderPrompt(folder) },
    { label: "Paste", disabled: !hasClip, action: () => pasteIntoFolder(folder.id) },
    { label: "Upload file here…", action: () => uploadToFolderPrompt(folder) },
    { label: "Download all to disk…", action: () => downloadFolderToDisk(folder) },
    { label: "Set upload channel", submenu: () => uploadChannelSubmenu(folder) },
    {
      label: "Color",
      submenu: () =>
        colorSubmenuItems(
          () => folder.color,
          (c) => setFolderColor(folder, c),
        ),
    },
    { label: "Rename…", action: () => renameFolderPrompt(folder) },
    { label: "Export as JSON…", action: () => exportFolder(folder) },
    { label: "Empty contents…", destructive: true, action: () => clearFolderContents(folder) },
    { label: "Delete", destructive: true, action: () => deleteFolder(folder) },
  ]);
}

function uploadChannelSubmenu(folder) {
  const mark = (id) => (folder.upload_chat_id === id ? "✓ " : "");
  const opts = [
    {
      label: `${folder.upload_chat_id == null ? "✓ " : ""}None (inherit parent)`,
      action: () => setFolderUploadChannel(folder, null),
    },
  ];
  if (state.savedMessages) {
    const sm = state.savedMessages;
    opts.push({
      label: `${mark(sm.chat_id)}${sm.title}`,
      action: () => setFolderUploadChannel(folder, sm.chat_id),
    });
  }
  for (const d of state.dialogs) {
    opts.push({
      label: `${mark(d.chat_id)}${d.title}`,
      action: () => setFolderUploadChannel(folder, d.chat_id),
    });
  }
  return opts;
}

async function setFolderUploadChannel(folder, chatId) {
  let folderId = folder.id;
  const oldChat = folder.upload_chat_id ?? null;
  try {
    await api.folders.setUploadChannel(folderId, chatId);
    pushHistory(
      "Set upload channel",
      () => api.folders.setUploadChannel(folderId, oldChat),
      () => api.folders.setUploadChannel(folderId, chatId),
      (m) => { folderId = m.get(folderId) ?? folderId; },
    );
    await loadFolders();
    toast(chatId == null ? "Upload channel cleared" : "Upload channel set");
  } catch (e) {
    toast(`Failed: ${e.message}`);
  }
}

// Build the right-click color picker submenu shared by folders and channels.
function colorSubmenuItems(getCurrent, apply) {
  const current = (getCurrent() || "").toLowerCase();
  const onSwatch = current && !COLOR_SWATCHES.some((c) => c.toLowerCase() === current);
  const items = COLOR_SWATCHES.map((c) => ({
    label: c.toUpperCase(),
    swatch: c,
    selected: current === c.toLowerCase(),
    action: () => apply(c),
  }));
  items.push({
    label: onSwatch ? current.toUpperCase() : "Custom…",
    swatch: onSwatch ? current : "#ffffff",
    selected: onSwatch,
    action: () => pickCustomColor(current, apply),
  });
  items.push({ label: "Default", selected: !current, action: () => apply(null) });
  return items;
}

// Native OS colour picker for an arbitrary hex value.
function pickCustomColor(current, apply) {
  const input = document.createElement("input");
  input.type = "color";
  input.value = /^#[0-9a-f]{6}$/i.test(current || "") ? current : FOLDER_DEFAULT_COLOR;
  input.style.cssText = "position:fixed;left:-9999px;opacity:0";
  document.body.appendChild(input);
  const cleanup = () => input.remove();
  input.addEventListener("change", () => { apply(input.value); cleanup(); });
  input.addEventListener("blur", cleanup, { once: true });
  input.click();
}

async function runFolderUpload(folder, name, doUpload) {
  const controller = new AbortController();
  const token = crypto.randomUUID();
  const t = toast(`⬆ ${name}`, true);
  const label = t.querySelector(".toast-label");
  const cancel = document.createElement("button");
  cancel.className = "toast-action toast-cancel";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", () => {
    cancel.disabled = true;
    controller.abort();
    api.transfers.cancelUpload(token).catch(() => {});
  });
  t.appendChild(cancel);
  const finish = (text, ttl) => {
    label.textContent = text;
    cancel.remove();
    t.querySelector("progress")?.remove();
    setTimeout(() => t.remove(), ttl);
  };
  // The Telegram send is the slow phase; poll its server-side progress.
  const progress = t.querySelector("progress");
  registerUploadController(token, controller);
  const poll = setInterval(async () => {
    try {
      const p = await api.folders.uploadProgress(token);
      if (progress && p.total > 0) {
        progress.max = p.total;
        progress.value = p.sent;
      }
    } catch {
      /* transient; next tick retries */
    }
  }, 500);
  try {
    const uploadPromise = doUpload(controller.signal, token);
    notifyTransferActivity();
    await uploadPromise;
    finish(`Uploaded “${name}”`, 4000);
    scheduleSyncStatusRefresh();
    if (state.view.kind === "folder" && state.view.id === folder.id) {
      await renderView();
    }
  } catch (e) {
    finish(e.name === "AbortError" ? "Upload canceled" : `Upload failed: ${e.message}`, 5000);
  } finally {
    clearInterval(poll);
    unregisterUploadController(token);
    notifyTransferActivity();
  }
}

export function uploadToFolderPrompt(folder) {
  // Prefer the launcher's native Open dialog: the webview's own file input
  // drops double-click selections on some hosts (WebKitGTK).
  const bridge = window.pywebview && window.pywebview.api;
  if (bridge && bridge.pick_file) {
    bridge.pick_file().then((picked) => {
      if (!picked || !picked.token) return;
      const name = String(picked.name || "upload.bin");
      runFolderUpload(folder, name, (signal, token) =>
        api.folders.uploadPath(folder.id, picked.token, signal, token),
      );
    });
    return;
  }
  const input = document.createElement("input");
  input.type = "file";
  input.addEventListener("change", () => {
    const file = input.files && input.files[0];
    if (!file) return;
    runFolderUpload(folder, file.name, (signal, token) =>
      api.folders.upload(folder.id, file, signal, token),
    );
  });
  input.click();
}

export function showLocalFileContext(ev, file) {
  ev.preventDefault();
  const run = (fn) => fn().catch((e) => toast(e.message));
  openContextMenu(ev.clientX, ev.clientY, [
    { label: "Open", action: () => run(() => api.downloads.openLocal(file.name)) },
    { label: "Show in folder", action: () => run(() => api.downloads.revealLocal(file.name)) },
  ]);
}

// Bulk-download every media item in a folder to disk (read-only). Confirms
// first so a large folder isn't fetched by accident; subfolders are excluded.
async function downloadFolderToDisk(folder) {
  let items;
  try {
    items = (await api.folders.contents(folder.id)).items || [];
  } catch (e) {
    toast(`Failed to load folder: ${e.message}`);
    return;
  }
  if (!items.length) {
    toast("Folder has no media to download");
    return;
  }
  const bytes = items.reduce((sum, m) => sum + (m.size || 0), 0);
  openModal({
    title: `Download “${folder.name}”?`,
    description:
      "Saves every file in this folder to your downloads location. Subfolders are not included; Telegram is not modified.",
    label: "",
    value: `${items.length} file${items.length === 1 ? "" : "s"}${bytes ? ` · ${humanSize(bytes)}` : ""}`,
    readonly: true,
    confirmLabel: "Download",
    onConfirm: () => {
      downloadFolderItems(items, folder.name);
      return true;
    },
  });
}

function openContextMenu(x, y, items) {
  const menu = $("#context-menu");
  menu.replaceChildren();
  for (const entry of items) {
    menu.appendChild(buildContextItem(entry));
  }
  menu.hidden = false;
  const maxLeft = Math.max(4, window.innerWidth - (menu.offsetWidth || 240) - 4);
  const maxTop = Math.max(4, window.innerHeight - menu.offsetHeight - 12);
  menu.style.left = `${Math.max(4, Math.min(x, maxLeft))}px`;
  menu.style.top = `${Math.max(4, Math.min(y, maxTop))}px`;
}

function buildContextItem(entry) {
  const li = document.createElement("li");
  li.setAttribute("role", "menuitem");
  li.textContent = entry.label;
  if (entry.destructive) li.style.color = "var(--destructive)";
  if (entry.disabled) {
    li.setAttribute("aria-disabled", "true");
    li.style.opacity = "0.5";
    li.style.cursor = "default";
    return li;
  }
  if (entry.submenu) {
    li.classList.add("has-submenu");
    li.setAttribute("aria-haspopup", "true");
    li.addEventListener("mouseenter", () => openSubmenu(li, entry.submenu()));
    li.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openSubmenu(li, entry.submenu());
    });
  } else if (entry.action) {
    li.addEventListener("click", () => { hideContextMenu(); entry.action(); });
  }
  return li;
}

function openSubmenu(anchor, items) {
  const sub = $("#context-submenu");
  sub.replaceChildren();
  if (!items.length) {
    const p = document.createElement("li");
    p.className = "empty";
    p.textContent = "No bookmark folders";
    sub.appendChild(p);
  } else {
    for (const entry of items) {
      const li = document.createElement("li");
      li.setAttribute("role", "menuitem");
      if (entry.swatch) {
        const sw = document.createElement("span");
        sw.className = "dot menu-swatch";
        sw.style.background = entry.swatch;
        li.appendChild(sw);
      }
      const text = document.createElement("span");
      text.className = "menu-text";
      text.textContent = entry.label;
      li.appendChild(text);
      if (entry.selected) li.classList.add("active");
      if (entry.disabled) {
        li.setAttribute("aria-disabled", "true");
        li.style.opacity = "0.5";
        li.style.cursor = "default";
      } else {
        li.addEventListener("click", () => { hideContextMenu(); entry.action(); });
      }
      sub.appendChild(li);
    }
  }
  const rect = anchor.getBoundingClientRect();
  sub.hidden = false;
  let left = rect.right + 2;
  if (left + sub.offsetWidth > window.innerWidth) left = rect.left - sub.offsetWidth - 2;
  sub.style.left = `${Math.max(4, left)}px`;
  sub.style.top = `${Math.max(4, Math.min(rect.top, window.innerHeight - sub.offsetHeight - 12))}px`;
}

export function hideContextMenu() {
  $("#context-menu").hidden = true;
  $("#context-submenu").hidden = true;
}

/* -------- Folder actions -------- */
export async function openNewFolderModal() {
  openModal({
    title: "New Folder",
    description: "Create a virtual bookmark folder. It groups Telegram messages without modifying them.",
    label: "Folder name",
    value: "",
    placeholder: "Untitled folder",
    confirmLabel: "Create",
    onConfirm: async (raw) => {
      const name = raw.trim();
      if (!name) return false;
      try {
        let id = (await api.folders.create(name)).id;
        pushHistory(
          `Create “${name}”`,
          () => api.folders.delete(id),
          async () => {
            const prevId = id;
            id = (await api.folders.create(name)).id;
            remapHistoryIds(new Map([[prevId, id]]));
          },
          (m) => { id = m.get(id) ?? id; },
        );
        await loadFolders();
        toast(`Created “${name}”`);
        return true;
      } catch (e) {
        toast(`Create failed: ${e.message}`);
        return false;
      }
    },
  });
}

async function newSubfolderPrompt(parent) {
  openModal({
    title: `New Subfolder in “${parent.name}”`,
    description: "Create a nested bookmark folder.",
    label: "Folder name",
    value: "",
    placeholder: "Untitled folder",
    confirmLabel: "Create",
    onConfirm: async (raw) => {
      const name = raw.trim();
      if (!name) return false;
      try {
        let parentId = parent.id;
        let id = (await api.folders.create(name, parentId)).id;
        pushHistory(
          `Create “${name}”`,
          () => api.folders.delete(id),
          async () => {
            const prevId = id;
            id = (await api.folders.create(name, parentId)).id;
            remapHistoryIds(new Map([[prevId, id]]));
          },
          (m) => {
            id = m.get(id) ?? id;
            parentId = m.get(parentId) ?? parentId;
          },
        );
        expandFolder(parentId);
        await loadFolders();
        toast(`Created “${name}”`);
        return true;
      } catch (e) {
        toast(`Create failed: ${e.message}`);
        return false;
      }
    },
  });
}

async function renameFolderPrompt(folder) {
  openModal({
    title: "Rename Folder",
    description: "",
    label: "New name",
    value: folder.name,
    confirmLabel: "Rename",
    onConfirm: async (raw) => {
      const name = raw.trim();
      if (!name || name === folder.name) return true;
      const oldName = folder.name;
      let folderId = folder.id;
      try {
        await api.folders.rename(folderId, name);
        pushHistory(
          `Rename to “${name}”`,
          () => api.folders.rename(folderId, oldName),
          () => api.folders.rename(folderId, name),
          (m) => { folderId = m.get(folderId) ?? folderId; },
        );
        await loadFolders();
        refreshSearchIfOpen();
        if (state.view.kind === "folder" && state.view.id === folderId) {
          state.view = { ...state.view, title: name };
          const titleEl = $("#view-title");
          if (titleEl) titleEl.textContent = name;
          renderPathbar();
        }
        return true;
      } catch (e) {
        toast(`Rename failed: ${e.message}`);
        return false;
      }
    },
  });
}

async function deleteFolder(folder) {
  openModal({
    title: `Delete “${folder.name}”?`,
    description: "The Telegram messages are not affected — only this bookmark folder is removed.",
    label: "",
    value: folder.name,
    readonly: true,
    confirmLabel: "Delete",
    destructive: true,
    onConfirm: async () => {
      try {
        // Capture the subtree first so the delete can be fully restored.
        let snapshot = await api.folders.snapshot(folder.id);
        const deletedIds = new Set((snapshot.folders || []).map((f) => f.id));
        deletedIds.add(folder.id);
        await api.folders.delete(folder.id);
        pushHistory(
          `Delete “${folder.name}”`,
          async () => {
            const prev = snapshot;
            snapshot = await api.folders.restore(prev);
            const idMap = buildSnapshotIdMap(prev, snapshot);
            remapHistoryIds(idMap);
          },
          () => api.folders.delete(snapshot.root_id),
          (m) => { snapshot = remapSnapshot(snapshot, m); },
        );
        await loadFolders();
        refreshSearchIfOpen();
        if (state.view.kind === "folder" && deletedIds.has(state.view.id)) {
          navigate({ kind: "place", id: "downloads", title: "Downloads" });
        }
        return true;
      } catch (e) {
        toast(`Delete failed: ${e.message}`);
        return false;
      }
    },
  });
}

async function clearFolderContents(folder) {
  openModal({
    title: `Empty “${folder.name}”?`,
    description:
      "Removes every file from this folder and its subfolders. The folders themselves stay, and the Telegram messages are not affected.",
    label: "",
    value: folder.name,
    readonly: true,
    confirmLabel: "Empty contents",
    destructive: true,
    onConfirm: async () => {
      try {
        const res = await api.folders.clearContents(folder.id);
        recordLinkHistory(
          `Empty “${folder.name}”`,
          (res.items || []).map((i) => ({
            op: "unlink",
            folderId: i.folder_id,
            chatId: i.chat_id,
            messageId: i.message_id,
          })),
        );
        await loadFolders();
        refreshSearchIfOpen();
        if (state.view.kind === "folder") await renderView();
        toast(`Removed ${res.removed} item${res.removed === 1 ? "" : "s"}`);
        return true;
      } catch (e) {
        toast(`Empty failed: ${e.message}`);
        return false;
      }
    },
  });
}

/* -------- Export / import folder structure -------- */
function safeFileName(name) {
  return (name || "folder").replace(/[\\/:*?"<>|]+/g, "_").trim() || "folder";
}

// Save JSON to a user-chosen path.
async function saveJson(filename, data) {
  const content = JSON.stringify(data, null, 2);
  if (window.pywebview?.api?.save_file) {
    return window.pywebview.api.save_file(filename, content);
  }
  const blob = new Blob([content], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return filename;
}

// File menu → export the whole bookmark tree (folders + links) to one JSON.
export async function exportAllFolders() {
  try {
    const data = await api.folders.export();
    const path = await saveJson("corbula-folders.json", data);
    if (path == null) return; // cancelled
    const n = data.folders.length;
    toast(`Exported ${n} folder${n === 1 ? "" : "s"}`);
  } catch (e) {
    toast(`Export failed: ${e.message}`);
  }
}

// Folder right-click → export that folder + subfolders to JSON.
async function exportFolder(folder) {
  try {
    const data = await api.folders.exportFolder(folder.id);
    const path = await saveJson(`${safeFileName(folder.name)}.json`, data);
    if (path == null) return; // cancelled
    toast(`Exported “${folder.name}”`);
  } catch (e) {
    toast(`Export failed: ${e.message}`);
  }
}

// File menu → import a previously exported JSON (creates DB rows only).
export function importFolders() {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = "application/json,.json";
  input.addEventListener("change", async () => {
    const file = input.files && input.files[0];
    if (!file) return;
    try {
      const data = JSON.parse(await file.text());
      const res = await api.folders.import(data);
      clearHistory();
      scheduleSyncStatusRefresh();
      await loadFolders(undefined, { refreshHome: false });
      refreshHomeIfOpen();
      toast(
        `Imported ${res.folders} folder${res.folders === 1 ? "" : "s"}, ` +
          `${res.items} item${res.items === 1 ? "" : "s"}`,
      );
    } catch (e) {
      toast(`Import failed: ${e.message}`);
    }
  });
  input.click();
}

export async function onDropOnFolder(ev, folderId) {
  ev.preventDefault();
  ev.stopPropagation();
  const multiRaw = ev.dataTransfer.getData("text/x-folders");
  const folderRaw = ev.dataTransfer.getData("text/x-folder");
  const itemRaw = ev.dataTransfer.getData("application/json");

  let folderIds = [];
  if (multiRaw) {
    try {
      const parsed = JSON.parse(multiRaw);
      if (Array.isArray(parsed)) folderIds = topLevelSelectedFolders(parsed);
    } catch {
      /* ignore */
    }
  } else if (folderRaw) {
    const single = Number(folderRaw);
    if (Number.isInteger(single) && single > 0) folderIds = [single];
  }

  if (folderIds.length >= 1) {
    await moveFoldersTo(folderIds, folderId);
  }

  if (!itemRaw) return;
  let payload;
  try {
    payload = JSON.parse(itemRaw);
  } catch {
    return;
  }
  if (!payload || typeof payload !== "object") return;
  const msgs = payload.items || [{ chat_id: payload.chat_id, message_id: payload.message_id }];
  // Dragged from a folder → move (link to target, unlink from source); dragged
  // from a channel → add (there is no source folder to remove from).
  const fromFolderId = payload.source === "folder" ? payload.folderId ?? null : null;
  await dropItemsOnFolder(msgs, folderId, fromFolderId);
}

async function dropItemsOnFolder(msgs, targetId, fromFolderId) {
  const refs = msgs.map((m) => ({ chat_id: m.chat_id, message_id: m.message_id }));
  if (!refs.length) return;
  const move = fromFolderId != null && fromFolderId !== targetId;
  const changes = [];
  try {
    for (const chunk of chunkItems(refs)) {
      if (move) {
        const res = await api.folders.bulkMove(fromFolderId, targetId, chunk);
        for (const it of res?.linked || []) {
          changes.push({ op: "link", folderId: targetId, chatId: it.chat_id, messageId: it.message_id });
        }
        for (const it of res?.unlinked || []) {
          changes.push({ op: "unlink", folderId: fromFolderId, chatId: it.chat_id, messageId: it.message_id });
        }
      } else {
        const res = await api.folders.bulkLink(targetId, chunk);
        for (const it of res?.affected || []) {
          changes.push({ op: "link", folderId: targetId, chatId: it.chat_id, messageId: it.message_id });
        }
      }
    }
  } catch (e) {
    toast(e.message);
    return;
  }
  if (!changes.length) return;
  const n = move
    ? changes.filter((c) => c.op === "unlink").length
    : changes.length;
  const target = state.folders.find((f) => f.id === targetId);
  const name = target ? target.name : "bookmark";
  recordLinkHistory(move ? `Move ${n} to “${name}”` : `Add ${n} to “${name}”`, changes);
  scheduleSyncStatusRefresh();
  refreshHomeIfOpen();
  refreshSearchIfOpen();
  if (move) {
    state.selection.clear();
    state.selectionAnchor = null;
  }
  if (
    state.view.kind === "folder" &&
    (state.view.id === targetId || state.view.id === fromFolderId)
  ) {
    await renderView();
  }
  toast(move ? `Moved ${n} to “${name}”` : `Added ${n} to “${name}”`);
}

async function removeFromFolder(msg) {
  if (state.view.kind !== "folder") return;
  try {
    await api.folders.removeMessage(state.view.id, msg.chat_id, msg.message_id);
    recordLinkHistory("Remove from bookmark", [
      { op: "unlink", folderId: state.view.id, chatId: msg.chat_id, messageId: msg.message_id },
    ]);
    toast("Removed from bookmark");
    await renderView();
    refreshHomeIfOpen();
  } catch (e) {
    toast(`Remove failed: ${e.message}`);
  }
}

// Remove every selected file from the open folder (Delete/Canc key) — same as
// the right-click "Remove from bookmark", applied to the whole selection.
export async function removeSelectedFromFolder() {
  if (!state.view || state.view.kind !== "folder" || state.selection.size === 0) return;
  const keys = new Set(state.selection);
  const targets = state.items.filter((m) => keys.has(`${m.chat_id}:${m.message_id}`));
  if (!targets.length) return;
  const folderId = state.view.id;
  const refs = targets.map((m) => ({ chat_id: m.chat_id, message_id: m.message_id }));
  const changes = [];
  try {
    for (const chunk of chunkItems(refs)) {
      const res = await api.folders.bulkUnlink(folderId, chunk);
      for (const it of res?.affected || []) {
        changes.push({
          op: "unlink",
          folderId,
          chatId: it.chat_id,
          messageId: it.message_id,
        });
      }
    }
  } catch (e) {
    toast(`Remove failed: ${e.message}`);
    return;
  }
  state.selection.clear();
  state.selectionAnchor = null;
  if (changes.length) {
    const removed = changes.length;
    recordLinkHistory(`Remove ${removed} item${removed === 1 ? "" : "s"}`, changes);
    scheduleSyncStatusRefresh();
    toast(`Removed ${removed} item${removed === 1 ? "" : "s"} from bookmark`);
    await renderView();
    refreshHomeIfOpen();
  }
}
