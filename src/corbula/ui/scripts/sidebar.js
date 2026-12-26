import { api } from "/scripts/api.js";
import {
  $, $$, state, toast, ACCENT, FOLDER_DEFAULT_COLOR, FOLDER_SVG, FOLDER_UPLOAD_SVG, CHANNEL_COLORS,
  SIDEBAR_WIDTH_KEY, SIDEBAR_COLLAPSED_KEY, COLLAPSED_FOLDERS_KEY, COLLAPSED_SECTIONS_KEY,
  SIDEBAR_DEFAULT_WIDTH, SIDEBAR_MIN_WIDTH, SIDEBAR_MAX_WIDTH,
  clampSidebarWidth, writeStorage, removeStorage, saveIdSet, saveStringSet,
  computeRangeSelection, topLevelSelectedFolders, isFolderDescendant,
} from "/scripts/core.js";
import { navigate, renderFilterTagChips, renderPathbar } from "/scripts/navigation.js";
import {
  refreshHomeIfOpen, repaintFolderView, clearContentSelection, notifySelectionChanged,
} from "/scripts/content.js";
import {
  showChannelContext, showSidebarFolderContext, onDropOnFolder, openNewFolderModal,
  showSmartViewContext, openSaveSmartViewModal,
} from "/scripts/contextmenu.js";
import { pushHistory } from "/scripts/history.js";
import { scheduleSyncStatusRefresh } from "/scripts/sync.js";
import { renderInspector } from "/scripts/inspector.js";

/* -------- Sidebar -------- */
const DRAG_EXPAND_MS = 600;
const SAVED_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4h12v16l-6-4-6 4z"/></svg>';
const SMART_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 5h18l-7 8v5l-4 2v-7z"/></svg>';
let dragExpandTimer = null;
let dragExpandFolderId = null;
let cancelResizeDrag = null;

function cancelDragExpand() {
  if (dragExpandTimer) {
    clearTimeout(dragExpandTimer);
    dragExpandTimer = null;
  }
  dragExpandFolderId = null;
}

function makeChevronSvg() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS
    ? document.createElementNS(ns, "svg")
    : document.createElement("svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.9");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS
    ? document.createElementNS(ns, "path")
    : document.createElement("path");
  path.setAttribute("d", "M6 4l4 4-4 4");
  svg.appendChild(path);
  return svg;
}

export function applySidebarLayout() {
  const width = clampSidebarWidth(state.sidebarWidth);
  state.sidebarWidth = width;
  document.documentElement?.style?.setProperty("--sidebar-w", `${width}px`);

  const collapsed = !!state.sidebarCollapsed;
  const sidebar = $("#sidebar");
  if (sidebar) {
    sidebar.hidden = collapsed;
    sidebar.classList.toggle("collapsed", collapsed);
  }
  const resizer = $("#sidebar-resizer");
  if (resizer) {
    resizer.hidden = collapsed;
    resizer.setAttribute("aria-valuenow", String(width));
  }
  const toggle = $("#toggle-sidebar");
  if (toggle) {
    const expanded = !collapsed;
    toggle.setAttribute("aria-expanded", String(expanded));
    toggle.setAttribute("aria-pressed", String(expanded));
    toggle.classList.toggle("active", expanded);
  }
}

export function setSidebarWidth(width, { persist = true } = {}) {
  const clamped = clampSidebarWidth(width);
  state.sidebarWidth = clamped;
  if (persist) writeStorage(SIDEBAR_WIDTH_KEY, clamped);
  applySidebarLayout();
  return clamped;
}

export function toggleSidebarCollapsed(force) {
  const next = typeof force === "boolean" ? force : !state.sidebarCollapsed;
  if (next && cancelResizeDrag) cancelResizeDrag();
  state.sidebarCollapsed = next;
  writeStorage(SIDEBAR_COLLAPSED_KEY, next ? "1" : "0");
  applySidebarLayout();
  return next;
}

export function applySectionCollapse() {
  for (const sec of $$(".sb-section[data-section]")) {
    const name = sec.dataset.section;
    const collapsed = state.collapsedSections.has(name);
    sec.classList.toggle("collapsed", collapsed);
    const btn = sec.querySelector("[data-section-toggle]");
    if (btn) btn.setAttribute("aria-expanded", String(!collapsed));
  }
}

export function toggleSectionCollapsed(name) {
  if (!name) return false;
  if (state.collapsedSections.has(name)) state.collapsedSections.delete(name);
  else state.collapsedSections.add(name);
  saveStringSet(COLLAPSED_SECTIONS_KEY, state.collapsedSections);
  applySectionCollapse();
  return state.collapsedSections.has(name);
}

export function toggleFolderCollapsed(folderId) {
  let collapsed;
  let pruned = false;
  if (state.collapsedFolders.has(folderId)) {
    state.collapsedFolders.delete(folderId);
    collapsed = false;
  } else {
    state.collapsedFolders.add(folderId);
    collapsed = true;
    for (const id of [...state.sidebarSelectedFolders]) {
      if (id !== folderId && isFolderDescendant(id, folderId)) {
        state.sidebarSelectedFolders.delete(id);
        pruned = true;
      }
    }
    if (
      state.sidebarSelectionAnchor != null &&
      state.sidebarSelectionAnchor !== folderId &&
      isFolderDescendant(state.sidebarSelectionAnchor, folderId)
    ) {
      state.sidebarSelectionAnchor = null;
    }
  }
  saveIdSet(COLLAPSED_FOLDERS_KEY, state.collapsedFolders);
  renderFolderTree();
  highlightSidebar();
  if (pruned) notifySelectionChanged();
  return collapsed;
}

export function expandFolder(folderId) {
  if (folderId == null || !state.collapsedFolders.delete(folderId)) return false;
  saveIdSet(COLLAPSED_FOLDERS_KEY, state.collapsedFolders);
  return true;
}

export function expandAncestorsOf(folderId) {
  if (folderId == null || !state.folders.length) return false;
  const byId = new Map(state.folders.map((f) => [f.id, f]));
  const target = byId.get(folderId);
  if (!target) return false;
  const visited = new Set([folderId]);
  let cur = target.parent_id != null ? byId.get(target.parent_id) : null;
  let changed = false;
  while (cur && !visited.has(cur.id)) {
    visited.add(cur.id);
    if (state.collapsedFolders.delete(cur.id)) changed = true;
    cur = cur.parent_id != null ? byId.get(cur.parent_id) : null;
  }
  if (changed) {
    saveIdSet(COLLAPSED_FOLDERS_KEY, state.collapsedFolders);
    renderFolderTree();
  }
  return changed;
}

export function resetSidebarAccountState() {
  cancelDragExpand();
  if (cancelResizeDrag) cancelResizeDrag();
  state.collapsedFolders.clear();
  state.sidebarSelectedFolders.clear();
  state.sidebarSelectionAnchor = null;
  removeStorage(COLLAPSED_FOLDERS_KEY);
}

export function syncSidebarSelectionDom() {
  for (const li of $$("#folders li[data-folder-id]")) {
    const id = Number(li.dataset.folderId);
    const sel = state.sidebarSelectedFolders.has(id);
    li.classList.toggle("selected", sel);
    if (sel) li.setAttribute("aria-selected", "true");
    else li.removeAttribute("aria-selected");
  }
}

export function clearSidebarSelection({ notify = true } = {}) {
  const had = state.sidebarSelectedFolders.size > 0;
  state.sidebarSelectedFolders.clear();
  syncSidebarSelectionDom();
  if (notify && had) notifySelectionChanged();
}

export function onSidebarFolderClick(ev, folder) {
  if (ev && (ev.shiftKey || ev.ctrlKey || ev.metaKey)) {
    ev.preventDefault?.();
    clearContentSelection({ notify: false });
    if (ev.shiftKey) {
      const rows = $$("#folders li[data-folder-id]");
      const orderedKeys = rows.map((r) => String(r.dataset.folderId));
      let anchorKey =
        state.sidebarSelectionAnchor != null ? String(state.sidebarSelectionAnchor) : null;
      if (
        (anchorKey == null || !orderedKeys.includes(anchorKey)) &&
        state.view?.kind === "folder" &&
        orderedKeys.includes(String(state.view.id))
      ) {
        anchorKey = String(state.view.id);
      }
      const existing = new Set([...state.sidebarSelectedFolders].map(String));
      const nextSel = computeRangeSelection(orderedKeys, anchorKey, String(folder.id), {
        existing,
        additive: !!(ev.ctrlKey || ev.metaKey),
      });
      state.sidebarSelectionAnchor =
        anchorKey != null && orderedKeys.includes(anchorKey) ? Number(anchorKey) : folder.id;
      state.sidebarSelectedFolders = new Set([...nextSel].map(Number));
      syncSidebarSelectionDom();
    } else {
      if (state.sidebarSelectedFolders.has(folder.id)) {
        state.sidebarSelectedFolders.delete(folder.id);
      } else {
        state.sidebarSelectedFolders.add(folder.id);
      }
      state.sidebarSelectionAnchor = state.sidebarSelectedFolders.size ? folder.id : null;
      syncSidebarSelectionDom();
    }
    notifySelectionChanged();
    return;
  }
  clearSidebarSelection({ notify: false });
  state.sidebarSelectionAnchor = folder.id;
  navigate({ kind: "folder", id: folder.id, title: folder.name });
}

export async function loadDialogs(force = false) {
  const [dialogs, hidden, savedMsg, orderRes, colorsRes] = await Promise.all([
    api.chats.list(force),
    api.settings.getHiddenChannels(),
    api.chats.savedMessages().catch(() => null),
    api.settings.getChannelOrder(),
    api.settings.getChannelColors().catch(() => ({ colors: {} })),
  ]);
  state.dialogs = dialogs;
  state.savedMessages = savedMsg;
  state.hiddenChannels = new Set(hidden.chat_ids);
  state.channelOrder = orderRes.chat_ids;
  state.channelColors = toColorMap(colorsRes.colors);
  renderDialogs();
}

// Reload only locally stored channel preferences (0 Telegram RPCs), e.g. after a sync pull.
export async function reloadChannelPrefs({ refreshHome = true } = {}) {
  const [hidden, orderRes, colorsRes] = await Promise.all([
    api.settings.getHiddenChannels(),
    api.settings.getChannelOrder(),
    api.settings.getChannelColors().catch(() => ({ colors: {} })),
  ]);
  state.hiddenChannels = new Set(hidden.chat_ids);
  state.channelOrder = orderRes.chat_ids;
  state.channelColors = toColorMap(colorsRes.colors);
  renderDialogs();
  highlightSidebar();
  if (refreshHome) refreshHomeIfOpen();
}

function applyChannelOrder(dialogs) {
  if (!state.channelOrder.length) return dialogs;
  const orderMap = new Map(state.channelOrder.map((id, i) => [id, i]));
  return [...dialogs].sort((a, b) => {
    const oa = orderMap.has(a.chat_id) ? orderMap.get(a.chat_id) : Infinity;
    const ob = orderMap.has(b.chat_id) ? orderMap.get(b.chat_id) : Infinity;
    return oa - ob;
  });
}

function uploadChannelIds() {
  return new Set(
    state.folders.map((f) => f.upload_chat_id).filter((id) => id != null),
  );
}

function renderDialogs() {
  const ul = $("#dialogs");
  ul.replaceChildren();
  const uploadIds = uploadChannelIds();

  if (state.savedMessages) {
    const sm = state.savedMessages;
    const row = makeSidebarRow({
      iconSvg: SAVED_SVG,
      color: FOLDER_DEFAULT_COLOR,
      label: sm.title,
      dataset: { chatId: sm.chat_id },
      onClick: () => navigate({ kind: "chat", id: sm.chat_id, title: sm.title }),
    });
    if (uploadIds.has(sm.chat_id)) row.classList.add("upload-target");
    row.addEventListener("contextmenu", (ev) => ev.preventDefault());
    ul.appendChild(row);
  }

  const ordered = applyChannelOrder(state.dialogs);
  let hiddenCount = 0;
  for (const d of ordered) {
    const isHidden = state.hiddenChannels.has(d.chat_id);
    if (isHidden) hiddenCount++;
    if (isHidden && !state.showHidden) continue;
    const row = makeSidebarRow({
      dot: channelColor(d.chat_id),
      label: d.title,
      badge: d.unread_count || null,
      dataset: { chatId: d.chat_id },
      onClick: () => navigate({ kind: "chat", id: d.chat_id, title: d.title }),
    });
    if (isHidden) row.classList.add("dimmed");
    if (uploadIds.has(d.chat_id)) row.classList.add("upload-target");
    row.draggable = true;
    row.classList.add("channel-reorderable");
    row.addEventListener("dragstart", (ev) => onChannelDragStart(ev, d));
    row.addEventListener("dragover", (ev) => onChannelDragOver(ev, row));
    row.addEventListener("dragleave", () => row.classList.remove("channel-drag-target"));
    row.addEventListener("drop", (ev) => onChannelDrop(ev, d, row));
    row.addEventListener("dragend", onChannelDragEnd);
    row.addEventListener("contextmenu", (ev) => showChannelContext(ev, d, isHidden));
    ul.appendChild(row);
  }
  const toggle = $("#channels-show-hidden");
  toggle.hidden = hiddenCount === 0;
  toggle.classList.toggle("active", state.showHidden);
  toggle.setAttribute("aria-pressed", String(state.showHidden));
}

function onChannelDragStart(ev, dialog) {
  ev.dataTransfer.effectAllowed = "move";
  ev.dataTransfer.setData("text/x-channel-reorder", String(dialog.chat_id));
  ev.currentTarget.classList.add("channel-dragging");
}

function onChannelDragOver(ev, row) {
  const raw = ev.dataTransfer.types.includes("text/x-channel-reorder");
  if (!raw) return;
  ev.preventDefault();
  ev.dataTransfer.dropEffect = "move";
  $$(".channel-drag-target", $("#dialogs")).forEach((el) =>
    el.classList.remove("channel-drag-target"),
  );
  row.classList.add("channel-drag-target");
}

function onChannelDrop(ev, targetDialog, row) {
  ev.preventDefault();
  row.classList.remove("channel-drag-target");
  const srcId = Number(ev.dataTransfer.getData("text/x-channel-reorder"));
  if (!srcId || srcId === targetDialog.chat_id) return;

  const ordered = applyChannelOrder(state.dialogs);
  const ids = ordered.map((d) => d.chat_id);
  const srcIdx = ids.indexOf(srcId);
  const tgtIdx = ids.indexOf(targetDialog.chat_id);
  if (srcIdx === -1 || tgtIdx === -1) return;

  ids.splice(srcIdx, 1);
  ids.splice(tgtIdx, 0, srcId);

  state.channelOrder = ids;
  renderDialogs();
  highlightSidebar();
  api.settings
    .setChannelOrder(ids)
    .then(() => scheduleSyncStatusRefresh())
    .catch((e) => toast(`Reorder failed: ${e.message}`));
}

function onChannelDragEnd(ev) {
  ev.currentTarget.classList.remove("channel-dragging");
  $$(".channel-drag-target", $("#dialogs")).forEach((el) =>
    el.classList.remove("channel-drag-target"),
  );
}

export async function hideChannel(d) {
  try {
    const res = await api.settings.hideChannel(d.chat_id);
    state.hiddenChannels = new Set(res.chat_ids);
    renderDialogs();
    refreshHomeIfOpen();
    scheduleSyncStatusRefresh();
    toast(`Hid "${d.title}"`);
  } catch (e) {
    toast(`Hide failed: ${e.message}`);
  }
}

export async function unhideChannel(d) {
  try {
    const res = await api.settings.unhideChannel(d.chat_id);
    state.hiddenChannels = new Set(res.chat_ids);
    renderDialogs();
    refreshHomeIfOpen();
    scheduleSyncStatusRefresh();
  } catch (e) {
    toast(`Unhide failed: ${e.message}`);
  }
}

export async function showAllChannels() {
  try {
    await api.settings.showAllChannels();
    state.hiddenChannels = new Set();
    state.showHidden = false;
    renderDialogs();
    refreshHomeIfOpen();
    scheduleSyncStatusRefresh();
    toast("All channels shown");
  } catch (e) {
    toast(`Failed: ${e.message}`);
  }
}

export function foldersSignature(folders) {
  return folders
    .map((f) => `${f.id}|${f.parent_id}|${f.name}|${f.sort_order}|${f.upload_chat_id}|${f.color ?? ""}`)
    .join(",");
}

export function renderFolderTree() {
  const ul = $("#folders");
  if (!ul) return;
  ul.replaceChildren();

  const byParent = new Map();
  for (const f of state.folders) {
    const key = f.parent_id ?? 0;
    if (!byParent.has(key)) byParent.set(key, []);
    byParent.get(key).push(f);
  }
  const visited = new Set();
  const renderLevel = (parentKey, depth) => {
    for (const f of byParent.get(parentKey) || []) {
      if (visited.has(f.id)) continue;
      visited.add(f.id);
      const children = (byParent.get(f.id) || []).filter((c) => !visited.has(c.id));
      const hasChildren = children.length > 0;
      const isCollapsed = hasChildren && state.collapsedFolders.has(f.id);
      ul.appendChild(buildFolderRow(f, depth, { hasChildren, isCollapsed }));
      if (hasChildren && !isCollapsed) renderLevel(f.id, depth + 1);
    }
  };
  renderLevel(0, 0);
}

export async function loadFolders(prefetched, { refreshHome = true } = {}) {
  const folders = prefetched || (await api.folders.list());
  state.folders = folders;
  state.foldersSig = foldersSignature(folders);
  const liveIds = new Set(folders.map((f) => f.id));
  let selChanged = false;
  for (const id of [...state.selectedFolders]) {
    if (!liveIds.has(id)) {
      state.selectedFolders.delete(id);
      selChanged = true;
    }
  }
  for (const id of [...state.sidebarSelectedFolders]) {
    if (!liveIds.has(id)) {
      state.sidebarSelectedFolders.delete(id);
      selChanged = true;
    }
  }
  if (
    typeof state.selectionAnchor === "string" &&
    state.selectionAnchor.startsWith("f:") &&
    !liveIds.has(Number(state.selectionAnchor.slice(2)))
  ) {
    state.selectionAnchor = null;
  }
  if (state.sidebarSelectionAnchor != null && !liveIds.has(state.sidebarSelectionAnchor)) {
    state.sidebarSelectionAnchor = null;
  }
  renderFolderTree();
  if (selChanged) notifySelectionChanged();

  $("#folders-empty").hidden = folders.length > 0;
  // Upload-channel highlights in the Channels list depend on folder bindings.
  if (state.dialogs.length || state.savedMessages) renderDialogs();
  highlightSidebar();
  if (state.view && state.view.kind === "folder") {
    const current = folders.find((f) => f.id === state.view.id);
    if (current && current.name !== state.view.title) {
      state.view = { ...state.view, title: current.name };
      const titleEl = $("#view-title");
      if (titleEl) titleEl.textContent = current.name;
    }
    renderPathbar();
  }
  // Nesting / upload-channel edits change the Home constellation's links.
  if (refreshHome) refreshHomeIfOpen();
  // Keep the open folder's subfolder tiles in sync with the tree (no refetch).
  repaintFolderView();
  renderInspector();
}

function buildFolderRow(f, depth, { hasChildren = false, isCollapsed = false } = {}) {
  let leading;
  if (hasChildren) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sb-chevron";
    btn.setAttribute("aria-label", isCollapsed ? `Expand ${f.name}` : `Collapse ${f.name}`);
    btn.setAttribute("aria-expanded", String(!isCollapsed));
    btn.appendChild(makeChevronSvg());
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      ev.preventDefault();
      const viaKeyboard = ev.detail === 0;
      toggleFolderCollapsed(f.id);
      if (viaKeyboard) $(`#folders li[data-folder-id="${f.id}"] .sb-chevron`)?.focus?.();
    });
    leading = btn;
  } else {
    const sp = document.createElement("span");
    sp.className = "sb-chevron-spacer";
    sp.setAttribute("aria-hidden", "true");
    leading = sp;
  }

  const row = makeSidebarRow({
    leading,
    iconSvg: f.upload_chat_id ? FOLDER_UPLOAD_SVG : FOLDER_SVG,
    color: f.color || FOLDER_DEFAULT_COLOR,
    label: f.name,
    dataset: { folderId: f.id, depth: String(depth) },
    onClick: (ev) => onSidebarFolderClick(ev, f),
  });
  row.classList.add("sb-tree-row");
  if (hasChildren) {
    row.addEventListener("keydown", (ev) => {
      if (ev.target !== row) return;
      if (ev.key === "ArrowRight" && state.collapsedFolders.has(f.id)) {
        ev.preventDefault();
        toggleFolderCollapsed(f.id);
        $(`#folders li[data-folder-id="${f.id}"]`)?.focus?.();
      } else if (ev.key === "ArrowLeft" && !state.collapsedFolders.has(f.id)) {
        ev.preventDefault();
        toggleFolderCollapsed(f.id);
        $(`#folders li[data-folder-id="${f.id}"]`)?.focus?.();
      }
    });
  }
  if (state.sidebarSelectedFolders.has(f.id)) {
    row.classList.add("selected");
    row.setAttribute("aria-selected", "true");
  }
  row.style.paddingLeft = `${8 + depth * 14}px`;
  if (depth > 0) {
    const guides = document.createElement("span");
    guides.className = "sb-tree-guides";
    guides.setAttribute("aria-hidden", "true");
    guides.style.paddingLeft = "16px";
    for (let i = 0; i < depth; i++) {
      const g = document.createElement("span");
      g.className = "sb-tree-guide";
      guides.appendChild(g);
    }
    row.appendChild(guides);
  }
  row.draggable = true;
  row.addEventListener("dragstart", (ev) => onFolderDragStart(ev, f));
  row.addEventListener("dragover", (ev) => onFolderRowDragOver(ev, row, f));
  row.addEventListener("dragleave", (ev) => {
    if (!ev.relatedTarget || !row.contains(ev.relatedTarget)) {
      clearFolderDropMarkers(row);
      if (dragExpandFolderId === f.id) cancelDragExpand();
    }
  });
  row.addEventListener("drop", (ev) => onFolderRowDrop(ev, row, f));
  row.addEventListener("dragend", cancelDragExpand);
  row.addEventListener("contextmenu", (ev) => showSidebarFolderContext(ev, f));
  return row;
}

// Ids of a parent's direct children, in their current display order
// (state.folders is already sorted by the backend on sort_order, name).
function siblingIds(parentId) {
  const key = parentId ?? null;
  return state.folders.filter((f) => (f.parent_id ?? null) === key).map((f) => f.id);
}

const FOLDER_DROP_CLASSES = ["drag-over", "drag-insert-before", "drag-insert-after"];

function clearFolderDropMarkers(row) {
  row.classList.remove(...FOLDER_DROP_CLASSES);
}

// Which third of the hovered row the folder is over: the edges reorder it as a
// sibling, the middle nests it inside. Item drops only ever nest.
let folderDropZone = null;

function parseDraggedFolderIds(ev) {
  const multiRaw = ev.dataTransfer.getData("text/x-folders");
  if (multiRaw) {
    try {
      const parsed = JSON.parse(multiRaw);
      if (Array.isArray(parsed) && parsed.length) {
        return topLevelSelectedFolders(parsed);
      }
    } catch {
      /* fall through to single id */
    }
  }
  const single = Number(ev.dataTransfer.getData("text/x-folder"));
  return Number.isInteger(single) && single > 0 ? [single] : [];
}

function onFolderDragStart(ev, folder) {
  ev.stopPropagation();
  ev.dataTransfer.effectAllowed = "move";
  if (state.sidebarSelectedFolders.size > 1 && state.sidebarSelectedFolders.has(folder.id)) {
    const topIds = topLevelSelectedFolders(state.sidebarSelectedFolders);
    ev.dataTransfer.setData("text/x-folders", JSON.stringify(topIds));
  }
  ev.dataTransfer.setData("text/x-folder", String(folder.id));
}

function scheduleDragExpand(folderId) {
  if (!state.collapsedFolders.has(folderId)) {
    cancelDragExpand();
    return;
  }
  if (dragExpandFolderId === folderId) return;
  cancelDragExpand();
  dragExpandFolderId = folderId;
  dragExpandTimer = setTimeout(() => {
    dragExpandTimer = null;
    dragExpandFolderId = null;
    if (state.collapsedFolders.delete(folderId)) {
      saveIdSet(COLLAPSED_FOLDERS_KEY, state.collapsedFolders);
      renderFolderTree();
      highlightSidebar();
    }
  }, DRAG_EXPAND_MS);
}

function onFolderRowDragOver(ev, row, f) {
  const types = ev.dataTransfer.types;
  const isFolder = types.includes("text/x-folder");
  const hasItems = types.includes("application/json");
  if (!isFolder && !hasItems) return;
  ev.preventDefault();
  clearFolderDropMarkers(row);
  if (!isFolder || hasItems) {
    ev.dataTransfer.dropEffect = hasItems && !isFolder ? "copy" : "move";
    row.classList.add("drag-over");
    folderDropZone = "nest";
    scheduleDragExpand(f.id);
    return;
  }
  ev.dataTransfer.dropEffect = "move";
  const rect = row.getBoundingClientRect();
  const offset = ev.clientY - rect.top;
  folderDropZone =
    offset < rect.height * 0.3 ? "before" : offset > rect.height * 0.7 ? "after" : "nest";
  row.classList.add(
    folderDropZone === "before"
      ? "drag-insert-before"
      : folderDropZone === "after"
        ? "drag-insert-after"
        : "drag-over",
  );
  if (folderDropZone === "nest") scheduleDragExpand(f.id);
  else cancelDragExpand();
}

function onFolderRowDrop(ev, row, f) {
  cancelDragExpand();
  const zone = folderDropZone;
  folderDropZone = null;
  clearFolderDropMarkers(row);
  const dragIds = parseDraggedFolderIds(ev);
  if (!dragIds.length) {
    onDropOnFolder(ev, f.id); // item drop → nest into this folder
    return;
  }
  ev.preventDefault();
  ev.stopPropagation();
  if (zone === "before" || zone === "after") {
    if (dragIds.length > 1) reorderMultipleFolders(dragIds, f, zone === "after");
    else if (dragIds[0] !== f.id) reorderFolder(dragIds[0], f, zone === "after");
  } else {
    onDropOnFolder(ev, f.id); // middle → reparent under this folder
  }
}

async function reorderMultipleFolders(rawIds, target, after) {
  const destParent = target.parent_id ?? null;
  const moveIds = topLevelSelectedFolders(rawIds).filter(
    (id) =>
      id !== target.id &&
      !isFolderDescendant(target.id, id) &&
      (destParent == null || !isFolderDescendant(destParent, id)),
  );
  if (!moveIds.length) return;
  const moveSet = new Set(moveIds);
  const oldParents = new Map();
  for (const id of moveIds) {
    const src = state.folders.find((x) => x.id === id);
    if (!src) continue;
    const p = src.parent_id ?? null;
    if (!oldParents.has(p)) oldParents.set(p, siblingIds(p));
  }
  let undoGroups = [...oldParents.entries()].map(([parentId, ids]) => ({ parentId, ids }));
  let destParentRef = destParent;
  let destIds = siblingIds(destParent).filter((id) => !moveSet.has(id));
  const tgtIdx = destIds.indexOf(target.id);
  destIds.splice(after ? tgtIdx + 1 : tgtIdx, 0, ...moveIds);
  const remapId = (m, id) => (id == null ? id : (m.get(id) ?? id));
  try {
    await api.folders.reorder(destParentRef, destIds);
    pushHistory(
      `Reorder ${moveIds.length} folders`,
      async () => {
        for (const g of undoGroups) await api.folders.reorder(g.parentId, g.ids);
      },
      () => api.folders.reorder(destParentRef, destIds),
      (m) => {
        destParentRef = remapId(m, destParentRef);
        destIds = destIds.map((id) => remapId(m, id));
        undoGroups = undoGroups.map((g) => ({
          parentId: remapId(m, g.parentId),
          ids: g.ids.map((id) => remapId(m, id)),
        }));
      },
    );
    state.sidebarSelectedFolders.clear();
    state.selectedFolders.clear();
    notifySelectionChanged();
    await loadFolders();
  } catch (e) {
    toast(`Reorder failed: ${e.message}`);
  }
}

async function moveFoldersToRootEnd(rawIds) {
  const moveIds = topLevelSelectedFolders(rawIds).filter((id) =>
    state.folders.some((f) => f.id === id),
  );
  if (!moveIds.length) return;
  if (moveIds.length === 1) return moveFolderToRootEnd(moveIds[0]);
  const moveSet = new Set(moveIds);
  const oldParents = new Map();
  for (const id of moveIds) {
    const src = state.folders.find((f) => f.id === id);
    const p = src?.parent_id ?? null;
    if (!oldParents.has(p)) oldParents.set(p, siblingIds(p));
  }
  let undoGroups = [...oldParents.entries()].map(([parentId, ids]) => ({ parentId, ids }));
  let rootIds = siblingIds(null).filter((id) => !moveSet.has(id));
  rootIds.push(...moveIds);
  const remapId = (m, id) => (id == null ? id : (m.get(id) ?? id));
  try {
    await api.folders.reorder(null, rootIds);
    pushHistory(
      `Move ${moveIds.length} folders`,
      async () => {
        for (const g of undoGroups) await api.folders.reorder(g.parentId, g.ids);
      },
      () => api.folders.reorder(null, rootIds),
      (m) => {
        rootIds = rootIds.map((id) => remapId(m, id));
        undoGroups = undoGroups.map((g) => ({
          parentId: remapId(m, g.parentId),
          ids: g.ids.map((id) => remapId(m, id)),
        }));
      },
    );
    state.sidebarSelectedFolders.clear();
    state.selectedFolders.clear();
    notifySelectionChanged();
    await loadFolders();
  } catch (e) {
    toast(`Move failed: ${e.message}`);
  }
}

async function reorderFolder(srcId, target, after) {
  const src = state.folders.find((x) => x.id === srcId);
  if (!src || srcId === target.id || isFolderDescendant(target.id, srcId)) return;
  let oldParent = src.parent_id ?? null;
  let oldSiblingIds = siblingIds(oldParent);
  let destParent = target.parent_id ?? null;
  if (destParent != null && isFolderDescendant(destParent, srcId)) return;
  let destIds = siblingIds(destParent).filter((id) => id !== srcId);
  const tgtIdx = destIds.indexOf(target.id);
  destIds.splice(after ? tgtIdx + 1 : tgtIdx, 0, srcId);
  const remapId = (m, id) => (id == null ? id : (m.get(id) ?? id));
  try {
    await api.folders.reorder(destParent, destIds);
    pushHistory(
      "Reorder folder",
      () => api.folders.reorder(oldParent, oldSiblingIds),
      () => api.folders.reorder(destParent, destIds),
      (m) => {
        oldParent = remapId(m, oldParent);
        destParent = remapId(m, destParent);
        oldSiblingIds = oldSiblingIds.map((id) => remapId(m, id));
        destIds = destIds.map((id) => remapId(m, id));
      },
    );
    await loadFolders();
  } catch (e) {
    toast(`Reorder failed: ${e.message}`);
  }
}

async function moveFolderToRootEnd(srcId) {
  const src = state.folders.find((f) => f.id === srcId);
  if (!src) return;
  let oldParent = src.parent_id ?? null;
  let oldSiblingIds = siblingIds(oldParent);
  let rootIds = siblingIds(null).filter((id) => id !== srcId);
  rootIds.push(srcId);
  const remapId = (m, id) => (id == null ? id : (m.get(id) ?? id));
  try {
    await api.folders.reorder(null, rootIds);
    pushHistory(
      "Move folder",
      () => api.folders.reorder(oldParent, oldSiblingIds),
      () => api.folders.reorder(null, rootIds),
      (m) => {
        oldParent = remapId(m, oldParent);
        oldSiblingIds = oldSiblingIds.map((id) => remapId(m, id));
        rootIds = rootIds.map((id) => remapId(m, id));
      },
    );
    await loadFolders();
  } catch (e) {
    toast(`Move failed: ${e.message}`);
  }
}

function makeSidebarRow({
  leading = null,
  icon,
  iconSvg = null,
  color = null,
  dot = null,
  label,
  badge = null,
  dataset = {},
  onClick,
}) {
  const li = document.createElement("li");
  li.setAttribute("tabindex", "0");
  for (const [k, v] of Object.entries(dataset)) li.dataset[k] = v;
  if (leading) li.appendChild(leading);
  let iconEl;
  if (dot) {
    iconEl = document.createElement("span");
    iconEl.className = "dot";
    iconEl.style.background = dot;
  } else {
    iconEl = document.createElement("span");
    iconEl.className = "sb-icon";
    if (iconSvg) {
      iconEl.innerHTML = iconSvg;
    } else {
      iconEl.textContent = icon;
    }
    if (color) iconEl.style.color = color;
  }
  const labelEl = document.createElement("span");
  labelEl.className = "sb-label";
  labelEl.textContent = label;
  li.append(iconEl, labelEl);
  if (badge) {
    const b = document.createElement("span");
    b.className = "sb-badge";
    b.textContent = badge;
    li.appendChild(b);
  }
  li.addEventListener("click", onClick);
  li.addEventListener("keydown", (ev) => {
    if (ev.target !== li) return;
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      onClick(ev);
    }
  });
  return li;
}

export function channelColor(chatId) {
  return (
    state.channelColors.get(chatId) ||
    CHANNEL_COLORS[Math.abs(chatId) % CHANNEL_COLORS.length]
  );
}

function toColorMap(colors) {
  return new Map(Object.entries(colors || {}).map(([k, v]) => [Number(k), v]));
}

export async function loadTagsAndSmartViews() {
  const [tagRes, smartViews] = await Promise.all([
    api.tags.list().catch(() => ({ tags: [], by_item: {} })),
    api.tags.listSmartViews().catch(() => []),
  ]);
  state.tags = Array.isArray(tagRes?.tags) ? tagRes.tags : [];
  state.tagsByItem = new Map(Object.entries(tagRes?.by_item || {}));
  state.smartViews = Array.isArray(smartViews) ? smartViews : [];
  renderSmartViews();
  renderSidebarTags();
  renderFilterTagChips();
  highlightSidebar();
  if (state.view && state.view.kind === "smart") {
    const current = state.smartViews.find((sv) => sv.id === state.view.id);
    if (current && current.name !== state.view.title) {
      state.view = { ...state.view, title: current.name };
      const titleEl = $("#view-title");
      if (titleEl) titleEl.textContent = current.name;
      renderPathbar();
    }
  }
  renderInspector();
}

export function renderSmartViews() {
  const ul = $("#smart-views");
  const empty = $("#smart-views-empty");
  if (!ul) return;
  ul.replaceChildren();
  for (const sv of state.smartViews) {
    const row = makeSidebarRow({
      iconSvg: SMART_SVG,
      color: sv.color || ACCENT,
      label: sv.name,
      dataset: { smartId: sv.id },
      onClick: () => navigate({ kind: "smart", id: sv.id, title: sv.name }),
    });
    row.addEventListener("contextmenu", (ev) => showSmartViewContext(ev, sv));
    ul.appendChild(row);
  }
  if (empty) empty.hidden = state.smartViews.length > 0 || state.tags.length > 0;
}

export function renderSidebarTags() {
  const wrap = $("#sidebar-tags");
  const empty = $("#smart-views-empty");
  if (!wrap) return;
  wrap.replaceChildren();
  if (!state.tags.length) {
    wrap.hidden = true;
    if (empty) empty.hidden = state.smartViews.length > 0;
    return;
  }
  wrap.hidden = false;
  if (empty) empty.hidden = true;
  for (const entry of state.tags) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "sb-tag-chip";
    btn.dataset.tag = entry.tag;
    const label = document.createElement("span");
    label.textContent = `#${entry.tag}`;
    const count = document.createElement("span");
    count.className = "sb-tag-count";
    count.textContent = String(entry.count);
    btn.append(label, count);
    btn.addEventListener("click", () => {
      navigate({ kind: "tag", id: entry.tag, title: `#${entry.tag}` });
    });
    wrap.appendChild(btn);
  }
}

function bindSidebarResizer() {
  const resizer = $("#sidebar-resizer");
  if (!resizer) return;
  let dragging = false;
  let startX = 0;
  let startWidth = state.sidebarWidth;

  const onMove = (ev) => {
    if (!dragging) return;
    setSidebarWidth(startWidth + (ev.clientX - startX), { persist: false });
  };

  const finishDrag = (ev) => {
    if (!dragging) return;
    dragging = false;
    cancelResizeDrag = null;
    resizer.classList.remove("dragging");
    document.documentElement?.classList?.remove("sidebar-resizing");
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", finishDrag);
    window.removeEventListener("pointercancel", finishDrag);
    window.removeEventListener("blur", finishDrag);
    try {
      if (ev && ev.pointerId != null) resizer.releasePointerCapture?.(ev.pointerId);
    } catch {
      /* ignore */
    }
    writeStorage(SIDEBAR_WIDTH_KEY, state.sidebarWidth);
  };

  resizer.addEventListener("pointerdown", (ev) => {
    if (ev.button !== 0 || state.sidebarCollapsed) return;
    ev.preventDefault();
    dragging = true;
    cancelResizeDrag = finishDrag;
    startX = ev.clientX;
    startWidth = state.sidebarWidth;
    resizer.classList.add("dragging");
    document.documentElement?.classList?.add("sidebar-resizing");
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finishDrag);
    window.addEventListener("pointercancel", finishDrag);
    window.addEventListener("blur", finishDrag);
    try {
      resizer.setPointerCapture?.(ev.pointerId);
    } catch {
      /* ignore */
    }
  });
  resizer.addEventListener("dblclick", () => setSidebarWidth(SIDEBAR_DEFAULT_WIDTH));
  resizer.addEventListener("keydown", (ev) => {
    if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      setSidebarWidth(state.sidebarWidth - 16);
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      setSidebarWidth(state.sidebarWidth + 16);
    } else if (ev.key === "Home") {
      ev.preventDefault();
      setSidebarWidth(SIDEBAR_MIN_WIDTH);
    } else if (ev.key === "End") {
      ev.preventDefault();
      setSidebarWidth(SIDEBAR_MAX_WIDTH);
    }
  });
}

export function bindSidebar() {
  applySidebarLayout();
  applySectionCollapse();
  bindSidebarResizer();
  $("#toggle-sidebar")?.addEventListener("click", () => toggleSidebarCollapsed());
  for (const btn of $$("[data-section-toggle]")) {
    btn.addEventListener("click", () => toggleSectionCollapsed(btn.dataset.sectionToggle));
  }
  $("#sidebar-new-folder").addEventListener("click", openNewFolderModal);
  $("#sidebar-new-smart-view")?.addEventListener("click", () => openSaveSmartViewModal());
  // The whole Bookmarks section is a "move to root" target, so a subfolder can
  // be dropped onto the title or the empty space below the rows; folder rows
  // keep their own nest target (their drop handler stops propagation).
  const bookmarksSection = $("#folders").closest(".sb-section");
  const overFolderRow = (ev) => ev.target.closest("li[data-folder-id]");
  bookmarksSection.addEventListener("dragover", (ev) => {
    if (!ev.dataTransfer.types.includes("text/x-folder") || overFolderRow(ev)) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = "move";
    bookmarksSection.classList.add("drag-over-root");
  });
  bookmarksSection.addEventListener("dragleave", (ev) => {
    if (!bookmarksSection.contains(ev.relatedTarget))
      bookmarksSection.classList.remove("drag-over-root");
  });
  bookmarksSection.addEventListener("drop", async (ev) => {
    bookmarksSection.classList.remove("drag-over-root");
    if (overFolderRow(ev)) return;
    const dragIds = parseDraggedFolderIds(ev);
    if (!dragIds.length) return;
    ev.preventDefault();
    await moveFoldersToRootEnd(dragIds);
  });
  const bindPlace = (sel, action) => {
    const el = $(sel);
    if (!el) return;
    el.addEventListener("click", action);
    el.addEventListener("keydown", (ev) => {
      if (ev.target !== el) return;
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        action();
      }
    });
  };
  bindPlace("#sb-places li[data-place='home']", () => {
    navigate({ kind: "place", id: "home", title: "Home" });
  });
  bindPlace("#sb-places li[data-place='search']", () => {
    navigate({ kind: "place", id: "search", title: "Search" });
    $("#search")?.focus();
  });
  bindPlace("#sb-places li[data-place='downloads']", () => {
    navigate({ kind: "place", id: "downloads", title: "Downloads" });
  });
  $("#channels-show-hidden").addEventListener("click", () => {
    state.showHidden = !state.showHidden;
    renderDialogs();
  });
}

export function highlightSidebar({ expandAncestors = false } = {}) {
  const { kind, id } = state.view || {};
  if (expandAncestors && kind === "folder") expandAncestorsOf(id);
  $$(".sb-list li").forEach((li) => {
    li.classList.remove("active");
    li.removeAttribute("aria-current");
  });
  $$("#sidebar-tags .sb-tag-chip").forEach((btn) => {
    btn.classList.remove("active");
    btn.setAttribute("aria-pressed", "false");
  });
  let li = null;
  if (kind === "chat") li = $(`#dialogs li[data-chat-id="${id}"]`);
  else if (kind === "folder") li = $(`#folders li[data-folder-id="${id}"]`);
  else if (kind === "smart") li = $(`#smart-views li[data-smart-id="${id}"]`);
  else if (kind === "place") li = $(`#sb-places li[data-place="${id}"]`);
  else if (kind === "tag") {
    for (const btn of $$("#sidebar-tags .sb-tag-chip")) {
      if (btn.dataset.tag === id) {
        btn.classList.add("active");
        btn.setAttribute("aria-pressed", "true");
      }
    }
  }
  if (li) {
    li.classList.add("active");
    li.setAttribute("aria-current", "page");
  }
}

export async function setFolderColor(folder, color) {
  let folderId = folder.id;
  const oldColor = folder.color ?? null;
  try {
    await api.folders.setColor(folderId, color);
    pushHistory(
      "Recolor folder",
      () => api.folders.setColor(folderId, oldColor),
      () => api.folders.setColor(folderId, color),
      (m) => { folderId = m.get(folderId) ?? folderId; },
    );
    await loadFolders(); // re-renders the sidebar icon and the Home graph node
  } catch (e) {
    toast(`Color failed: ${e.message}`);
  }
}

export async function setFoldersColor(folders, color) {
  const list = (folders || []).filter(Boolean);
  if (!list.length) return;
  if (list.length === 1) return setFolderColor(list[0], color);
  let entries = list.map((f) => ({ id: f.id, oldColor: f.color ?? null }));
  const applied = [];
  try {
    for (const entry of entries) {
      await api.folders.setColor(entry.id, color);
      applied.push(entry);
    }
  } catch (e) {
    toast(`Color failed: ${e.message}`);
  }
  if (!applied.length) return;
  entries = applied;
  pushHistory(
    `Recolor ${entries.length} folders`,
    async () => {
      for (const e of entries) await api.folders.setColor(e.id, e.oldColor);
    },
    async () => {
      for (const e of entries) await api.folders.setColor(e.id, color);
    },
    (m) => {
      entries = entries.map((e) => ({ ...e, id: m.get(e.id) ?? e.id }));
    },
  );
  await loadFolders();
}

export async function setChannelColor(dialog, color) {
  try {
    const res = await api.settings.setChannelColor(dialog.chat_id, color);
    state.channelColors = toColorMap(res.colors);
    renderDialogs();
    highlightSidebar();
    refreshHomeIfOpen();
    scheduleSyncStatusRefresh();
  } catch (e) {
    toast(`Color failed: ${e.message}`);
  }
}
