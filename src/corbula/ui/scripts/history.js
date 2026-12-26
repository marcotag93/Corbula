import { api } from "/scripts/api.js";
import { state, toast } from "/scripts/core.js";
import { loadFolders } from "/scripts/sidebar.js";
import { renderView, refreshHomeIfOpen, refreshSearchIfOpen } from "/scripts/content.js";
import { renderPathbar } from "/scripts/navigation.js";
import { scheduleSyncStatusRefresh } from "/scripts/sync.js";

/* -------- Undo / redo (folder + file actions) -------- */
// Each entry is a command with async undo()/redo() closures and an optional
// remap(idMap) hook invoked when a restored folder subtree receives fresh IDs.
const history = { undo: [], redo: [] };
const HISTORY_LIMIT = 100;

export function isDefinitiveHistoryError(err) {
  const status = err && typeof err.status === "number" ? err.status : null;
  return status === 404 || status === 409;
}

// Match restored folders back to their pre-delete IDs so earlier history entries
// continue pointing at the recreated rows.
export function buildSnapshotIdMap(oldSnap, newSnap) {
  const idMap = new Map();
  if (!oldSnap || !newSnap) return idMap;
  if (oldSnap.root_id != null && newSnap.root_id != null) {
    idMap.set(oldSnap.root_id, newSnap.root_id);
  }
  const byParent = (folders) => {
    const map = new Map();
    for (const f of folders || []) {
      const list = map.get(f.parent_id) || [];
      list.push(f);
      map.set(f.parent_id, list);
    }
    return map;
  };
  const oldChildren = byParent(oldSnap.folders);
  const newChildren = byParent(newSnap.folders);
  const sig = (f) =>
    `${f.sort_order ?? 0}|${f.name}|${f.icon ?? ""}|${f.color ?? ""}|${f.upload_chat_id ?? ""}`;

  const queue = [[oldSnap.root_id, newSnap.root_id]];
  const visited = new Set([oldSnap.root_id]);
  while (queue.length) {
    const [oldParent, newParent] = queue.shift();
    const oList = oldChildren.get(oldParent) || [];
    const nList = [...(newChildren.get(newParent) || [])];
    for (const oldF of oList) {
      if (visited.has(oldF.id)) continue;
      let idx = nList.findIndex((nf) => sig(nf) === sig(oldF));
      if (idx === -1) idx = nList.findIndex((nf) => nf.name === oldF.name);
      if (idx === -1) continue;
      const [newF] = nList.splice(idx, 1);
      idMap.set(oldF.id, newF.id);
      visited.add(oldF.id);
      queue.push([oldF.id, newF.id]);
    }
  }
  return idMap;
}

export function remapSnapshot(snapshot, idMap) {
  if (!snapshot || !idMap || !idMap.size) return snapshot;
  const mapId = (id) => (id == null ? id : (idMap.get(id) ?? id));
  return {
    ...snapshot,
    root_id: mapId(snapshot.root_id),
    folders: (snapshot.folders || []).map((f) => ({
      ...f,
      id: mapId(f.id),
      parent_id: mapId(f.parent_id),
    })),
    items: (snapshot.items || []).map((it) => ({
      ...it,
      folder_id: mapId(it.folder_id),
    })),
  };
}

export function remapHistoryIds(idMap) {
  if (!idMap || !idMap.size) return;
  for (const stack of [history.undo, history.redo]) {
    for (const entry of stack) {
      if (typeof entry.remap === "function") entry.remap(idMap);
    }
  }
}

export function pushHistory(label, undo, redo, remap = null) {
  history.undo.push({ label, undo, redo, remap });
  if (history.undo.length > HISTORY_LIMIT) history.undo.shift();
  history.redo.length = 0;
  scheduleSyncStatusRefresh();
}

export function clearHistory() {
  history.undo.length = 0;
  history.redo.length = 0;
}

export function historySizes() {
  return { undo: history.undo.length, redo: history.redo.length };
}

const MAX_BULK_ITEMS = 2000;

// Apply a list of link/unlink changes; `invert` flips and reverses them (undo).
// Batches contiguous same-op, same-folder edits into atomic bulk calls.
async function applyChanges(changes, invert) {
  const ordered = invert ? [...changes].reverse() : changes;
  const batches = [];
  for (const c of ordered) {
    const op = invert ? (c.op === "link" ? "unlink" : "link") : c.op;
    const prev = batches[batches.length - 1];
    if (
      prev &&
      prev.op === op &&
      prev.folderId === c.folderId &&
      prev.items.length < MAX_BULK_ITEMS
    ) {
      prev.items.push({ chat_id: c.chatId, message_id: c.messageId });
    } else {
      batches.push({
        op,
        folderId: c.folderId,
        items: [{ chat_id: c.chatId, message_id: c.messageId }],
      });
    }
  }
  for (const batch of batches) {
    if (batch.op === "link") {
      if (batch.items.length > 1 && api.folders.bulkLink) {
        await api.folders.bulkLink(batch.folderId, batch.items);
      } else {
        const it = batch.items[0];
        try {
          await api.folders.addItem(batch.folderId, it.chat_id, it.message_id);
        } catch (e) {
          if (!/already linked/i.test(e.message)) throw e;
        }
      }
    } else if (batch.items.length > 1 && api.folders.bulkUnlink) {
      await api.folders.bulkUnlink(batch.folderId, batch.items);
    } else {
      const it = batch.items[0];
      await api.folders.removeMessage(batch.folderId, it.chat_id, it.message_id);
    }
  }
}

export function recordLinkHistory(label, changes) {
  if (!changes.length) return;
  pushHistory(
    label,
    () => applyChanges(changes, true),
    () => applyChanges(changes, false),
    (idMap) => {
      for (const c of changes) {
        if (idMap.has(c.folderId)) c.folderId = idMap.get(c.folderId);
      }
    },
  );
}

async function runHistory(from, to, verb) {
  const entry = from.pop();
  if (!entry) return;
  try {
    await (from === history.undo ? entry.undo() : entry.redo());
  } catch (e) {
    if (isDefinitiveHistoryError(e)) {
      toast(`${verb} skipped (${entry.label}): ${e.message}`);
    } else {
      from.push(entry);
      toast(`${verb} failed: ${e.message}`);
    }
    return;
  }
  to.push(entry);
  scheduleSyncStatusRefresh();
  await loadFolders(undefined, { refreshHome: false });
  if (state.view && state.view.kind === "folder") await renderView();
  renderPathbar();
  refreshHomeIfOpen();
  refreshSearchIfOpen();
  toast(`${verb}: ${entry.label}`);
}

export const undoLast = () => runHistory(history.undo, history.redo, "Undo");
export const redoLast = () => runHistory(history.redo, history.undo, "Redo");
