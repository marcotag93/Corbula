import { api } from "/scripts/api.js";
import {
  $, $$, state, toast, TEAL, FOLDER_SVG, FOLDER_UPLOAD_SVG, CHANNEL_COLORS,
} from "/scripts/core.js";
import { navigate } from "/scripts/navigation.js";
import { refreshHomeIfOpen, repaintFolderView } from "/scripts/content.js";
import {
  showChannelContext, showFolderContext, onDropOnFolder, openNewFolderModal,
} from "/scripts/contextmenu.js";
import { pushHistory } from "/scripts/history.js";

/* -------- Sidebar -------- */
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
      icon: "⭐",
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

let channelDragId = null;

function onChannelDragStart(ev, dialog) {
  channelDragId = dialog.chat_id;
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
  api.settings.setChannelOrder(ids).catch((e) => toast(`Reorder failed: ${e.message}`));
}

function onChannelDragEnd(ev) {
  channelDragId = null;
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
    toast("All channels shown");
  } catch (e) {
    toast(`Failed: ${e.message}`);
  }
}

export function foldersSignature(folders) {
  return folders
    .map((f) => `${f.id}|${f.parent_id}|${f.name}|${f.sort_order}|${f.upload_chat_id}`)
    .join(",");
}

export async function loadFolders(prefetched) {
  const folders = prefetched || (await api.folders.list());
  state.folders = folders;
  state.foldersSig = foldersSignature(folders);
  const ul = $("#folders");
  ul.replaceChildren();

  const byParent = new Map();
  for (const f of folders) {
    const key = f.parent_id ?? 0;
    if (!byParent.has(key)) byParent.set(key, []);
    byParent.get(key).push(f);
  }
  const renderLevel = (parentKey, depth) => {
    for (const f of byParent.get(parentKey) || []) {
      ul.appendChild(buildFolderRow(f, depth));
      renderLevel(f.id, depth + 1);
    }
  };
  renderLevel(0, 0);

  $("#folders-empty").hidden = folders.length > 0;
  // Upload-channel highlights in the Channels list depend on folder bindings.
  if (state.dialogs.length || state.savedMessages) renderDialogs();
  // Nesting / upload-channel edits change the Home constellation's links.
  refreshHomeIfOpen();
  // Keep the open folder's subfolder tiles in sync with the tree (no refetch).
  repaintFolderView();
}

function buildFolderRow(f, depth) {
  const row = makeSidebarRow({
    iconSvg: f.upload_chat_id ? FOLDER_UPLOAD_SVG : FOLDER_SVG,
    color: f.color || TEAL,
    label: f.name,
    dataset: { folderId: f.id },
    onClick: () => navigate({ kind: "folder", id: f.id, title: f.name }),
  });
  row.style.paddingLeft = `${12 + depth * 14}px`;
  row.draggable = true;
  row.addEventListener("dragstart", (ev) => onFolderDragStart(ev, f));
  row.addEventListener("dragover", (ev) => onFolderRowDragOver(ev, row, f));
  row.addEventListener("dragleave", () => clearFolderDropMarkers(row));
  row.addEventListener("drop", (ev) => onFolderRowDrop(ev, row, f));
  row.addEventListener("contextmenu", (ev) => showFolderContext(ev, f));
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

function onFolderDragStart(ev, folder) {
  ev.stopPropagation();
  ev.dataTransfer.effectAllowed = "move";
  ev.dataTransfer.setData("text/x-folder", String(folder.id));
}

function onFolderRowDragOver(ev, row, f) {
  const types = ev.dataTransfer.types;
  const isFolder = types.includes("text/x-folder");
  if (!isFolder && !types.includes("application/json")) return;
  ev.preventDefault();
  clearFolderDropMarkers(row);
  if (!isFolder) {
    ev.dataTransfer.dropEffect = "copy";
    row.classList.add("drag-over");
    folderDropZone = "nest";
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
}

function onFolderRowDrop(ev, row, f) {
  const zone = folderDropZone;
  folderDropZone = null;
  clearFolderDropMarkers(row);
  const srcId = Number(ev.dataTransfer.getData("text/x-folder"));
  if (!srcId) {
    onDropOnFolder(ev, f.id); // item drop → nest into this folder
    return;
  }
  ev.preventDefault();
  ev.stopPropagation();
  if (srcId === f.id) return;
  if (zone === "before" || zone === "after") {
    reorderFolder(srcId, f, zone === "after");
  } else {
    onDropOnFolder(ev, f.id); // middle → reparent under this folder
  }
}

async function reorderFolder(srcId, target, after) {
  const src = state.folders.find((x) => x.id === srcId);
  if (!src) return;
  const oldParent = src.parent_id ?? null;
  const oldSiblingIds = siblingIds(oldParent);
  const destParent = target.parent_id ?? null;
  const destIds = siblingIds(destParent).filter((id) => id !== srcId);
  const tgtIdx = destIds.indexOf(target.id);
  destIds.splice(after ? tgtIdx + 1 : tgtIdx, 0, srcId);
  try {
    await api.folders.reorder(destParent, destIds);
    pushHistory(
      "Reorder folder",
      () => api.folders.reorder(oldParent, oldSiblingIds),
      () => api.folders.reorder(destParent, destIds),
    );
    await loadFolders();
  } catch (e) {
    toast(`Reorder failed: ${e.message}`);
  }
}

async function moveFolderToRootEnd(srcId) {
  const src = state.folders.find((f) => f.id === srcId);
  if (!src) return;
  const oldParent = src.parent_id ?? null;
  const oldSiblingIds = siblingIds(oldParent);
  const rootIds = siblingIds(null).filter((id) => id !== srcId);
  rootIds.push(srcId);
  try {
    await api.folders.reorder(null, rootIds);
    pushHistory(
      "Move folder",
      () => api.folders.reorder(oldParent, oldSiblingIds),
      () => api.folders.reorder(null, rootIds),
    );
    await loadFolders();
  } catch (e) {
    toast(`Move failed: ${e.message}`);
  }
}

function makeSidebarRow({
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
  for (const [k, v] of Object.entries(dataset)) li.dataset[k] = v;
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
      if (color) iconEl.style.color = color;
    } else {
      iconEl.textContent = icon;
    }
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

export function bindSidebar() {
  $("#sidebar-new-folder").addEventListener("click", openNewFolderModal);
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
    const raw = ev.dataTransfer.getData("text/x-folder");
    if (!raw) return;
    ev.preventDefault();
    await moveFolderToRootEnd(Number(raw));
  });
  $("#sb-places li[data-place='home']").addEventListener("click", () => {
    navigate({ kind: "place", id: "home", title: "Home" });
  });
  $("#sb-places li[data-place='search']").addEventListener("click", () => {
    navigate({ kind: "place", id: "search", title: "Search" });
  });
  $("#sb-places li[data-place='downloads']").addEventListener("click", () => {
    navigate({ kind: "place", id: "downloads", title: "Downloads" });
  });
  $("#channels-show-hidden").addEventListener("click", () => {
    state.showHidden = !state.showHidden;
    renderDialogs();
  });
}

export function highlightSidebar() {
  $$(".sb-list li").forEach((li) => li.classList.remove("active"));
  const { kind, id } = state.view;
  let li = null;
  if (kind === "chat") li = $(`#dialogs li[data-chat-id="${id}"]`);
  else if (kind === "folder") li = $(`#folders li[data-folder-id="${id}"]`);
  else if (kind === "place") li = $(`#sb-places li[data-place="${id}"]`);
  if (li) li.classList.add("active");
}

export async function setFolderColor(folder, color) {
  const oldColor = folder.color ?? null;
  try {
    await api.folders.setColor(folder.id, color);
    pushHistory(
      "Recolor folder",
      () => api.folders.setColor(folder.id, oldColor),
      () => api.folders.setColor(folder.id, color),
    );
    await loadFolders(); // re-renders the sidebar icon and the Home graph node
  } catch (e) {
    toast(`Color failed: ${e.message}`);
  }
}

export async function setChannelColor(dialog, color) {
  try {
    const res = await api.settings.setChannelColor(dialog.chat_id, color);
    state.channelColors = toColorMap(res.colors);
    renderDialogs();
    highlightSidebar();
    refreshHomeIfOpen();
  } catch (e) {
    toast(`Color failed: ${e.message}`);
  }
}
