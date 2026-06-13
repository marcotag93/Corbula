import { api } from "/scripts/api.js";
import { $, state, toast, humanSize, COLOR_SWATCHES, TEAL } from "/scripts/core.js";
import {
  openFile, isVideoFile, download, downloadAndReveal, playInVlc, downloadFolderItems,
} from "/scripts/viewer.js";
import { recordLinkHistory, pushHistory } from "/scripts/history.js";
import { renderView, refreshHomeIfOpen } from "/scripts/content.js";
import {
  setChannelColor, unhideChannel, showAllChannels, hideChannel, setFolderColor, loadFolders,
} from "/scripts/sidebar.js";
import { renderPathbar, navigate } from "/scripts/navigation.js";
import { openModal } from "/scripts/modal.js";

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

export function showItemContext(ev, msg, source) {
  ev.preventDefault();
  // A multi-selection that includes the clicked item gets the bulk menu.
  if (state.selection.size > 1 && state.selection.has(`${msg.chat_id}:${msg.message_id}`)) {
    return showSelectionContext(ev, source);
  }
  const items = [
    { label: "Open", action: () => openFile(msg) },
  ];
  if (isVideoFile(msg.mime_type || "", (msg.file_name || "").toLowerCase())) {
    items.push({ label: "Open in VLC", action: () => playInVlc(msg) });
  }
  items.push(
    { label: "Copy", action: () => setClipboard("copy", [msg], null) },
    {
      label: "Cut",
      action: () => setClipboard("cut", [msg], source === "folder" ? state.view.id : null),
    },
    { label: "Download", action: () => download(msg) },
    { label: "Download & show in folder", action: () => downloadAndReveal(msg) },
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

function bookmarkSubmenuItems(msg, mode, currentFolderId = null) {
  const targets = state.folders.filter((f) => f.id !== currentFolderId);
  if (!targets.length) {
    return [{ label: "No bookmark folders", disabled: true }];
  }
  return targets.map((f) => ({
    label: f.name,
    action: async () => {
      try {
        await api.folders.addItem(f.id, msg.chat_id, msg.message_id);
        const changes = [
          { op: "link", folderId: f.id, chatId: msg.chat_id, messageId: msg.message_id },
        ];
        if (mode === "move" && currentFolderId != null) {
          await api.folders.removeMessage(currentFolderId, msg.chat_id, msg.message_id);
          changes.push({
            op: "unlink",
            folderId: currentFolderId,
            chatId: msg.chat_id,
            messageId: msg.message_id,
          });
          await renderView();
        }
        recordLinkHistory(mode === "move" ? `Move to “${f.name}”` : `Add to “${f.name}”`, changes);
        refreshHomeIfOpen();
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
  for (const m of msgs) download(m);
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
  const changes = [];
  for (const m of msgs) {
    try {
      await api.folders.addItem(folder.id, m.chat_id, m.message_id);
      changes.push({ op: "link", folderId: folder.id, chatId: m.chat_id, messageId: m.message_id });
    } catch (e) {
      if (!/already linked/i.test(e.message)) {
        toast(e.message);
        continue;
      }
    }
    if (mode === "move" && currentFolderId != null) {
      try {
        await api.folders.removeMessage(currentFolderId, m.chat_id, m.message_id);
        changes.push({
          op: "unlink", folderId: currentFolderId, chatId: m.chat_id, messageId: m.message_id,
        });
      } catch (e) {
        toast(e.message);
      }
    }
  }
  if (!changes.length) return;
  recordLinkHistory(
    mode === "move" ? `Move ${msgs.length} to “${folder.name}”` : `Add ${msgs.length} to “${folder.name}”`,
    changes,
  );
  refreshHomeIfOpen();
  if (mode === "move") {
    state.selection.clear();
    await renderView();
  }
  toast(mode === "move" ? `Moved to “${folder.name}”` : `Added to “${folder.name}”`);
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
  const oldChat = folder.upload_chat_id ?? null;
  try {
    await api.folders.setUploadChannel(folder.id, chatId);
    pushHistory(
      "Set upload channel",
      () => api.folders.setUploadChannel(folder.id, oldChat),
      () => api.folders.setUploadChannel(folder.id, chatId),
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
  input.value = /^#[0-9a-f]{6}$/i.test(current || "") ? current : TEAL;
  input.style.cssText = "position:fixed;left:-9999px;opacity:0";
  document.body.appendChild(input);
  const cleanup = () => input.remove();
  input.addEventListener("change", () => { apply(input.value); cleanup(); });
  input.addEventListener("blur", cleanup, { once: true });
  input.click();
}

async function runFolderUpload(folder, name, doUpload) {
  const controller = new AbortController();
  const t = toast(`⬆ ${name}`, true);
  const label = t.querySelector(".toast-label");
  const cancel = document.createElement("button");
  cancel.className = "toast-action toast-cancel";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", () => {
    cancel.disabled = true;
    controller.abort();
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
  const token = crypto.randomUUID();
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
    await doUpload(controller.signal, token);
    finish(`Uploaded “${name}”`, 4000);
    if (state.view.kind === "folder" && state.view.id === folder.id) {
      await renderView();
    }
  } catch (e) {
    finish(e.name === "AbortError" ? "Upload canceled" : `Upload failed: ${e.message}`, 5000);
  } finally {
    clearInterval(poll);
  }
}

export function uploadToFolderPrompt(folder) {
  // Prefer the launcher's native Open dialog: the webview's own file input
  // drops double-click selections on some hosts (WebKitGTK).
  const bridge = window.pywebview && window.pywebview.api;
  if (bridge && bridge.pick_file) {
    bridge.pick_file().then((path) => {
      if (!path) return;
      const name = String(path).split(/[\\/]/).pop() || "upload.bin";
      runFolderUpload(folder, name, (signal, token) =>
        api.folders.uploadPath(folder.id, path, signal, token),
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
  menu.style.left = `${Math.min(x, window.innerWidth - 240)}px`;
  menu.style.top = `${Math.min(y, window.innerHeight - menu.offsetHeight - 12)}px`;
}

function buildContextItem(entry) {
  const li = document.createElement("li");
  li.textContent = entry.label;
  if (entry.destructive) li.style.color = "var(--destructive)";
  if (entry.disabled) {
    li.style.opacity = "0.5";
    li.style.cursor = "default";
    return li;
  }
  if (entry.submenu) {
    li.classList.add("has-submenu");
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
  sub.style.top = `${Math.min(rect.top, window.innerHeight - sub.offsetHeight - 12)}px`;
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
          async () => { id = (await api.folders.create(name)).id; },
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
        let id = (await api.folders.create(name, parent.id)).id;
        pushHistory(
          `Create “${name}”`,
          () => api.folders.delete(id),
          async () => { id = (await api.folders.create(name, parent.id)).id; },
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
      try {
        await api.folders.rename(folder.id, name);
        pushHistory(
          `Rename to “${name}”`,
          () => api.folders.rename(folder.id, oldName),
          () => api.folders.rename(folder.id, name),
        );
        await loadFolders();
        if (state.view.kind === "folder" && state.view.id === folder.id) {
          state.view = { ...state.view, title: name };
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
        await api.folders.delete(folder.id);
        pushHistory(
          `Delete “${folder.name}”`,
          async () => { snapshot = await api.folders.restore(snapshot); },
          () => api.folders.delete(snapshot.root_id),
        );
        await loadFolders();
        if (state.view.kind === "folder" && state.view.id === folder.id) {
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
      await loadFolders();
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
  const folderRaw = ev.dataTransfer.getData("text/x-folder");
  if (folderRaw) {
    const srcId = Number(folderRaw);
    if (!srcId || srcId === folderId) return;
    const src = state.folders.find((f) => f.id === srcId);
    const oldParent = src ? src.parent_id : null;
    const oldSort = src ? src.sort_order : 0;
    try {
      await api.folders.move(srcId, folderId);
      pushHistory(
        "Move folder",
        () => api.folders.move(srcId, oldParent, oldSort),
        () => api.folders.move(srcId, folderId),
      );
      await loadFolders();
    } catch (e) {
      toast(`Move failed: ${e.message}`);
    }
    return;
  }
  const raw = ev.dataTransfer.getData("application/json");
  if (!raw) return;
  const payload = JSON.parse(raw);
  const msgs = payload.items || [{ chat_id: payload.chat_id, message_id: payload.message_id }];
  // Dragged from a folder → move (link to target, unlink from source); dragged
  // from a channel → add (there is no source folder to remove from).
  const fromFolderId = payload.source === "folder" ? payload.folderId ?? null : null;
  await dropItemsOnFolder(msgs, folderId, fromFolderId);
}

async function dropItemsOnFolder(msgs, targetId, fromFolderId) {
  const move = fromFolderId != null && fromFolderId !== targetId;
  const changes = [];
  for (const m of msgs) {
    try {
      await api.folders.addItem(targetId, m.chat_id, m.message_id);
      changes.push({ op: "link", folderId: targetId, chatId: m.chat_id, messageId: m.message_id });
    } catch (e) {
      if (!/already linked/i.test(e.message)) {
        toast(e.message);
        continue;
      }
    }
    if (move) {
      try {
        await api.folders.removeMessage(fromFolderId, m.chat_id, m.message_id);
        changes.push({
          op: "unlink", folderId: fromFolderId, chatId: m.chat_id, messageId: m.message_id,
        });
      } catch (e) {
        toast(e.message);
      }
    }
  }
  if (!changes.length) return;
  const n = msgs.length;
  const target = state.folders.find((f) => f.id === targetId);
  const name = target ? target.name : "bookmark";
  recordLinkHistory(move ? `Move ${n} to “${name}”` : `Add ${n} to “${name}”`, changes);
  refreshHomeIfOpen();
  if (move) state.selection.clear();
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
  const changes = [];
  for (const m of targets) {
    try {
      await api.folders.removeMessage(folderId, m.chat_id, m.message_id);
      changes.push({ op: "unlink", folderId, chatId: m.chat_id, messageId: m.message_id });
    } catch (e) {
      toast(`Remove failed: ${e.message}`);
    }
  }
  state.selection.clear();
  if (changes.length) {
    const removed = changes.length;
    recordLinkHistory(`Remove ${removed} item${removed === 1 ? "" : "s"}`, changes);
    toast(`Removed ${removed} item${removed === 1 ? "" : "s"} from bookmark`);
    await renderView();
    refreshHomeIfOpen();
  }
}
