import { api } from "/scripts/api.js";
import { state, toast } from "/scripts/core.js";
import { loadFolders } from "/scripts/sidebar.js";
import { renderView, refreshHomeIfOpen } from "/scripts/content.js";
import { renderPathbar } from "/scripts/navigation.js";
import { schedulePush } from "/scripts/sync.js";

/* -------- Undo / redo (folder + file actions) -------- */
// Each entry is a command with async undo()/redo() closures. File actions are
// expressed as link/unlink change lists.
const history = { undo: [], redo: [] };
const HISTORY_LIMIT = 100;

export function pushHistory(label, undo, redo) {
  history.undo.push({ label, undo, redo });
  if (history.undo.length > HISTORY_LIMIT) history.undo.shift();
  history.redo.length = 0;
  schedulePush(); // mirror the structure change to other machines
}

export function clearHistory() {
  history.undo.length = 0;
  history.redo.length = 0;
}

// Apply a list of link/unlink changes; `invert` flips and reverses them (undo).
async function applyChanges(changes, invert) {
  const ordered = invert ? [...changes].reverse() : changes;
  for (const c of ordered) {
    const op = invert ? (c.op === "link" ? "unlink" : "link") : c.op;
    if (op === "link") {
      try {
        await api.folders.addItem(c.folderId, c.chatId, c.messageId);
      } catch (e) {
        if (!/already linked/i.test(e.message)) throw e;
      }
    } else {
      await api.folders.removeMessage(c.folderId, c.chatId, c.messageId);
    }
  }
}

export function recordLinkHistory(label, changes) {
  if (!changes.length) return;
  pushHistory(
    label,
    () => applyChanges(changes, true),
    () => applyChanges(changes, false),
  );
}

async function runHistory(from, to, verb) {
  const entry = from.pop();
  if (!entry) return;
  try {
    await (from === history.undo ? entry.undo() : entry.redo());
  } catch (e) {
    from.push(entry);
    toast(`${verb} failed: ${e.message}`);
    return;
  }
  to.push(entry);
  await loadFolders();
  if (state.view && state.view.kind === "folder") await renderView();
  renderPathbar();
  refreshHomeIfOpen();
  schedulePush(); // an undo/redo is itself a structure change to propagate
  toast(`${verb}: ${entry.label}`);
}

export const undoLast = () => runHistory(history.undo, history.redo, "Undo");
export const redoLast = () => runHistory(history.redo, history.undo, "Redo");
