import { api } from "/scripts/api.js";
import { CorbulaGraph } from "/scripts/graph.js";
import {
  $, $$, state, toast, TEAL, humanSize, truncate, GRAPH_POS_KEY, FOLDER_SVG, FOLDER_UPLOAD_SVG,
} from "/scripts/core.js";
import { onGraphZoom, onGraphPan, navigate, configureZoomSlider } from "/scripts/navigation.js";
import { channelColor } from "/scripts/sidebar.js";
import { openFile } from "/scripts/viewer.js";
import {
  showItemContext, showFolderContext, showLocalFileContext, onDropOnFolder,
} from "/scripts/contextmenu.js";

/* -------- Content view -------- */
export async function renderView() {
  const v = $("#view");
  if (state.graph) {
    state.graph.destroy();
    state.graph = null;
  }
  v.classList.remove("view-home");
  v.replaceChildren();
  $("#empty").hidden = true;
  state.items = [];
  state.itemsSig = "";
  state.feed = null;
  state.source = state.view ? state.view.kind : "";
  updateToolbar();
  updateStatus(0, 0);

  if (!state.view) return;
  if (state.view.kind === "place" && state.view.id === "home") {
    await renderHome();
    return;
  }
  if (state.view.kind === "place" && state.view.id === "downloads") {
    await renderDownloads();
    return;
  }
  if (isSearchView()) {
    runLibrarySearch();
    return;
  }

  // Channels page lazily and search the whole channel server-side.
  if (state.view.kind === "chat") {
    startChatFeed(state.search.trim());
    return;
  }

  let items = [];
  try {
    const listing = await api.folders.contents(state.view.id);
    items = listing.items;
  } catch (e) {
    toast(`Failed to load: ${e.message}`);
    return;
  }

  renderItems(items, state.view.kind);
}

/* -------- Channel feed (paginated + server search) -------- */
export function startChatFeed(search) {
  state.feed = { chatId: state.view.id, search, offsetId: 0, loading: false, done: false };
  state.items = [];
  state.itemsSig = "";
  state.source = "chat";
  $("#view").scrollTop = 0;
  paintItems();
  loadChatFeed();
}

async function loadChatFeed() {
  const feed = state.feed;
  if (!feed || feed.loading || feed.done) return;
  feed.loading = true;
  try {
    const page = await api.chats.messages(feed.chatId, {
      offsetId: feed.offsetId,
      search: feed.search,
    });
    if (state.feed !== feed) return; // navigated away mid-flight
    feed.offsetId = page.next_offset_id;
    feed.done = page.next_offset_id === 0;
    const from = state.items.length;
    state.items = state.items.concat(page.items);
    state.itemsSig = itemsSignature(state.items);
    // Append in place (preserving scroll) on the default Newest order; any other
    // sort spans all loaded pages and needs a full repaint.
    paintItems(from > 0 && state.sort === "Newest" ? { append: true, from } : {});
    maybeFillViewport();
  } catch (e) {
    if (state.feed === feed) toast(`Failed to load: ${e.message}`);
  } finally {
    feed.loading = false;
  }
}

function maybeFillViewport() {
  const feed = state.feed;
  if (!feed || feed.done || feed.loading) return;
  const v = $("#view");
  if (v.scrollHeight <= v.clientHeight + 4) loadChatFeed();
}

export function onViewScroll() {
  const feed = state.feed;
  if (!feed || feed.done || feed.loading) return;
  const v = $("#view");
  if (v.scrollTop + v.clientHeight >= v.scrollHeight - 400) loadChatFeed();
}

/* -------- Library search (whole-library, local DB) -------- */
export function isSearchView() {
  return !!state.view && state.view.kind === "place" && state.view.id === "search";
}

export async function runLibrarySearch() {
  const q = state.search.trim();
  state.source = "search";
  state.feed = null;
  if (!q) {
    state.items = [];
    state.itemsSig = "";
    $("#view").replaceChildren();
    showEmptyState("Search your library", "Type to find bookmarked media by name.");
    updateStatus(0, 0);
    return;
  }
  let res;
  try {
    res = await api.folders.search(q);
  } catch (e) {
    toast(`Search failed: ${e.message}`);
    return;
  }
  // Drop a stale response if the user navigated away or kept typing.
  if (!isSearchView() || state.search.trim() !== q) return;
  renderItems(res.items.map((h) => h.message), "search");
}

/* -------- Home graph -------- */
async function renderHome() {
  const v = $("#view");
  v.classList.add("view-home");
  const data = await buildGraphData();
  v.innerHTML =
    '<canvas class="gcv" id="graph-canvas"></canvas>' +
    '<div class="gtip" id="graph-tip"></div>' +
    '<div class="glegend">' +
    '<div class="lgi"><span class="lgd" style="background:#41d3da"></span>Bookmark folder</div>' +
    '<div class="lgi"><span class="lgd" style="background:#7aa2f7"></span>Channel</div>' +
    '<div class="lgi"><span class="lgln"></span>nesting&nbsp;&nbsp;<span class="lgln bind"></span>upload channel</div>' +
    '<div class="lgi"><span class="lgsz"><i style="width:6px;height:6px"></i><i style="width:13px;height:13px"></i></span>size = folder volume</div>' +
    "</div>" +
    '<div class="ghint">drag spheres · right-drag to pan · scroll to zoom · click to open</div>';
  state.graph = new CorbulaGraph($("#graph-canvas"), {
    data,
    tooltip: $("#graph-tip"),
    positions: loadGraphPositions(),
    zoom: state.graphZoom,
    pan: state.graphPan,
    onOpen: openGraphNode,
    onMove: saveGraphPosition,
    onZoom: onGraphZoom,
    onPan: onGraphPan,
  });
  $("#status-count").textContent = `${data.nodes.length} nodes`;
  $("#status-size").textContent = `${data.links.length} links`;
}

async function buildGraphData() {
  const nodes = [];
  const links = [];

  // Folders are sized by their content volume (curated, cheap to total).
  const volumes = await Promise.all(state.folders.map((f) => folderVolume(f.id)));
  state.folders.forEach((f, i) => {
    const { bytes, count } = volumes[i];
    nodes.push({
      id: `f${f.id}`,
      label: f.name,
      type: "folder",
      color: f.color || TEAL,
      bytes,
      count,
      sizeLabel: bytes ? humanSize(bytes) : "empty",
    });
    if (f.parent_id != null) {
      links.push({ source: `f${f.parent_id}`, target: `f${f.id}`, kind: "nest" });
    }
    if (f.upload_chat_id != null) {
      links.push({ source: `f${f.id}`, target: `c${f.upload_chat_id}`, kind: "bind" });
    }
  });

  // Channels are uniform nodes — not sized by their content (bytes = 0).
  if (state.savedMessages) {
    const sm = state.savedMessages;
    nodes.push({ id: `c${sm.chat_id}`, label: sm.title, type: "channel", color: "#e3b341", bytes: 0 });
  }
  for (const d of state.dialogs) {
    if (state.hiddenChannels.has(d.chat_id)) continue;
    nodes.push({ id: `c${d.chat_id}`, label: d.title, type: "channel", color: channelColor(d.chat_id), bytes: 0 });
  }

  return { nodes, links };
}

async function folderVolume(folderId) {
  try {
    const listing = await api.folders.contents(folderId);
    const bytes = listing.items.reduce((sum, m) => sum + (m.size || 0), 0);
    return { bytes, count: listing.items.length };
  } catch {
    return { bytes: 0, count: 0 };
  }
}

function openGraphNode(node) {
  const id = Number(node.id.slice(1));
  if (node.type === "folder") {
    const f = state.folders.find((x) => x.id === id);
    if (f) navigate({ kind: "folder", id: f.id, title: f.name });
    return;
  }
  if (state.savedMessages && state.savedMessages.chat_id === id) {
    navigate({ kind: "chat", id, title: state.savedMessages.title });
    return;
  }
  const d = state.dialogs.find((x) => x.chat_id === id);
  if (d) navigate({ kind: "chat", id: d.chat_id, title: d.title });
}

function loadGraphPositions() {
  try {
    return JSON.parse(localStorage.getItem(GRAPH_POS_KEY)) || {};
  } catch {
    return {};
  }
}

function saveGraphPosition(id, x, y) {
  const positions = loadGraphPositions();
  positions[id] = { x, y };
  localStorage.setItem(GRAPH_POS_KEY, JSON.stringify(positions));
}

export function refreshHomeIfOpen() {
  if (state.view && state.view.kind === "place" && state.view.id === "home") renderView();
}

// Redraw the open folder's subfolder tiles + media items from memory (no
// refetch) when the folder tree changed, so subfolders appear/update at once.
export function repaintFolderView() {
  if (state.view && state.view.kind === "folder") paintItems();
}

function updateToolbar() {
  const view = state.view;
  const isHome = !!view && view.kind === "place" && view.id === "home";
  $("#view-title").textContent = view ? view.title : "";
  $("#view-subtitle").textContent = view ? locationSubtitle(view) : "";
  const isFolder = !!view && view.kind === "folder";
  $("#upload-here").hidden = !isFolder;
  let placeholder = "Search this folder";
  if (view && view.kind === "chat") placeholder = "Search this channel";
  else if (isSearchView()) placeholder = "Search all bookmarks";
  $("#search").placeholder = placeholder;
  $("#sort-chip").hidden = isHome;
  $("#filter-wrap").hidden = isHome;
  markFilterChip();
  $("#sort-label").textContent = state.sort;
  configureZoomSlider();
}

function locationSubtitle(view) {
  if (view.kind === "place" && view.id === "home") return "· library map";
  if (view.kind === "place" && view.id === "search") return "· all bookmarks · media only";
  if (view.kind === "folder") return "· bookmark folder · media only";
  if (view.kind === "chat") {
    const saved = state.savedMessages && state.savedMessages.chat_id === view.id;
    return saved ? "· personal channel · media only" : "· channel · media only";
  }
  return "· local downloads";
}

export function itemsSignature(items) {
  return items.map((m) => `${m.chat_id}:${m.message_id}`).join(",");
}

export function renderItems(items, source) {
  state.items = items;
  state.source = source;
  state.itemsSig = itemsSignature(items);
  paintItems();
}

export function paintItems({ append = false, from = 0 } = {}) {
  // Local downloads render their own tiles (search / sort repaints land here).
  if (state.view && state.view.kind === "place" && state.view.id === "downloads") {
    paintDownloads();
    return;
  }
  // The append fast-path assumes shown === items (no filter drops rows); a live
  // facet filter breaks that, so fall back to a full repaint while it's on.
  if (append && filtersActive()) {
    append = false;
    from = 0;
  }
  const v = $("#view");
  // Subfolders live inside their parent folder, like a normal file manager.
  const folders = append ? [] : subfoldersForView();
  const shown = sortItems(filterItems(state.items));
  if (!append) v.replaceChildren();
  if (!folders.length && !shown.length) {
    if (state.search.trim() || filtersActive())
      showEmptyState("No matches", "Nothing here matches your search or filters.");
    else showEmptyState("Folder is Empty", "No media in this location.");
    updateStatus(0, 0);
    return;
  }
  $("#empty").hidden = true;
  const frag = document.createDocumentFragment();
  for (const f of folders) frag.appendChild(buildFolderTile(f));
  for (const m of append ? shown.slice(from) : shown) {
    frag.appendChild(buildItem(m, state.source));
  }
  v.appendChild(frag);
  updateStatus(shown.length, folders.length);
}

// Child folders of the open bookmark folder, name-filtered by the search box.
function subfoldersForView() {
  if (!state.view || state.view.kind !== "folder") return [];
  const q = state.search.trim().toLowerCase();
  return state.folders
    .filter((f) => f.parent_id === state.view.id)
    .filter((f) => !q || f.name.toLowerCase().includes(q))
    .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name));
}

function filterItems(items) {
  let out = items;
  // Channel feeds and library search are already searched server-side.
  if (!state.feed && state.source !== "search") {
    const q = state.search.trim().toLowerCase();
    if (q) out = out.filter((m) => displayName(m).toLowerCase().includes(q));
  }
  return applyFacets(out);
}

export function filtersActive() {
  const f = state.filters;
  return !!(f.kind || f.minMB != null || f.maxMB != null);
}

function facetKind(msg) {
  const mime = msg.mime_type || "";
  if (mime.startsWith("image/")) return "image";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  return "doc";
}

function applyFacets(items) {
  if (!filtersActive()) return items;
  const f = state.filters;
  const min = f.minMB != null ? f.minMB * 1024 * 1024 : null;
  const max = f.maxMB != null ? f.maxMB * 1024 * 1024 : null;
  return items.filter((m) => {
    if (f.kind && facetKind(m) !== f.kind) return false;
    const size = m.size || 0;
    if (min != null && size < min) return false;
    if (max != null && size > max) return false;
    return true;
  });
}

// Mark the toolbar Filter chip active while any facet is set.
export function markFilterChip() {
  $("#filter-chip").classList.toggle("active", filtersActive());
}

function sortItems(items) {
  if (state.sort === "Name") {
    return [...items].sort((a, b) => displayName(a).localeCompare(displayName(b)));
  }
  if (state.sort === "Size") {
    return [...items].sort((a, b) => (b.size || 0) - (a.size || 0));
  }
  return items; // Newest: keep the server order
}

function showEmptyState(title, hint) {
  $("#empty").hidden = false;
  $("#empty .empty-title").textContent = title;
  $("#empty .empty-hint").textContent = hint;
}

// A subfolder shown inside its parent folder. Double-click opens it (like any
// file manager); it is also a drop target and itself draggable, mirroring the
// sidebar rows so reparenting / moving items works the same here.
function buildFolderTile(folder) {
  const item = document.createElement("div");
  item.className = "item folder-item";
  item.draggable = true;
  item.dataset.folderId = folder.id;
  item.title = folder.name;

  const thumb = document.createElement("div");
  thumb.className = "thumb folder-thumb";
  thumb.style.cssText = thumbStyle("doc");
  const glyph = document.createElement("span");
  glyph.className = "folder-glyph";
  glyph.innerHTML = folder.upload_chat_id ? FOLDER_UPLOAD_SVG : FOLDER_SVG;
  glyph.style.color = folder.color || TEAL;
  thumb.appendChild(glyph);

  const meta = document.createElement("div");
  meta.className = "meta";
  const fn = document.createElement("div");
  fn.className = "fn";
  fn.textContent = folder.name;
  const fm = document.createElement("div");
  fm.className = "fm";
  fm.textContent = "Folder";
  meta.append(fn, fm);

  item.append(thumb, meta);

  const open = () => navigate({ kind: "folder", id: folder.id, title: folder.name });
  item.addEventListener("dblclick", open);
  item.addEventListener("contextmenu", (ev) => showFolderContext(ev, folder));
  item.addEventListener("dragstart", (ev) => {
    ev.stopPropagation();
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/x-folder", String(folder.id));
  });
  item.addEventListener("dragover", (ev) => {
    const types = ev.dataTransfer.types;
    if (!types.includes("text/x-folder") && !types.includes("application/json")) return;
    ev.preventDefault();
    ev.dataTransfer.dropEffect = types.includes("text/x-folder") ? "move" : "copy";
    item.classList.add("drag-over");
  });
  item.addEventListener("dragleave", () => item.classList.remove("drag-over"));
  item.addEventListener("drop", (ev) => {
    item.classList.remove("drag-over");
    onDropOnFolder(ev, folder.id);
  });
  return item;
}

/* -------- Downloads place (local files on disk) -------- */
const EXT_MIME = {
  jpg: "image/jpeg", jpeg: "image/jpeg", png: "image/png", gif: "image/gif", webp: "image/webp",
  mp4: "video/mp4", m4v: "video/mp4", mkv: "video/x-matroska", avi: "video/x-msvideo",
  mov: "video/quicktime", webm: "video/webm",
  mp3: "audio/mpeg", m4a: "audio/mp4", flac: "audio/flac", ogg: "audio/ogg",
  wav: "audio/wav", opus: "audio/opus",
  pdf: "application/pdf", zip: "application/zip", rar: "application/x-rar-compressed",
  "7z": "application/x-7z-compressed", gz: "application/gzip",
};

function localMime(name) {
  const dot = name.lastIndexOf(".");
  const ext = dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
  return EXT_MIME[ext] || "";
}

async function renderDownloads() {
  let files = [];
  try {
    files = await api.downloads.files();
  } catch (e) {
    toast(`Failed to load downloads: ${e.message}`);
    return;
  }
  // Reuse the message-item filter/sort path: name + mime mirror MessageOut.
  state.items = files.map((f) => ({ ...f, file_name: f.name, mime_type: localMime(f.name) }));
  state.source = "downloads";
  state.itemsSig = "";
  paintDownloads();
}

function paintDownloads() {
  const v = $("#view");
  v.replaceChildren();
  const shown = sortItems(filterItems(state.items));
  if (!shown.length) {
    if (state.search.trim() || filtersActive()) {
      showEmptyState("No matches", "Nothing here matches your search or filters.");
    } else {
      showEmptyState("No downloads yet", "Files you download with Corbula appear here.");
    }
    updateStatus(0, 0);
    return;
  }
  $("#empty").hidden = true;
  const frag = document.createDocumentFragment();
  for (const f of shown) frag.appendChild(buildLocalFileTile(f));
  v.appendChild(frag);
  updateStatus(shown.length, 0);
}

function buildLocalFileTile(file) {
  const item = document.createElement("div");
  item.className = "item";
  item.title = file.name;

  const kind = mediaKind(file);
  const thumb = document.createElement("div");
  thumb.className = "thumb";
  thumb.style.cssText = thumbStyle(kind);
  const code = document.createElement("span");
  code.className = "code";
  code.textContent = typeCode(file);
  thumb.appendChild(code);

  const meta = document.createElement("div");
  meta.className = "meta";
  const fn = document.createElement("div");
  fn.className = "fn";
  fn.textContent = file.name;
  const fm = document.createElement("div");
  fm.className = "fm";
  const parts = [typeCode(file), humanSize(file.size)];
  if (file.mtime_iso) parts.push(file.mtime_iso.slice(0, 10));
  fm.textContent = parts.join(" · ");
  meta.append(fn, fm);

  item.append(thumb, meta);
  item.addEventListener("dblclick", () => {
    api.downloads.openLocal(file.name).catch((e) => toast(`Open failed: ${e.message}`));
  });
  item.addEventListener("contextmenu", (ev) => showLocalFileContext(ev, file));
  return item;
}

function buildItem(msg, source) {
  const item = document.createElement("div");
  item.className = "item";
  item.draggable = true;
  item.dataset.chatId = msg.chat_id;
  item.dataset.messageId = msg.message_id;
  item.title = displayName(msg);

  const kind = mediaKind(msg);
  const thumb = document.createElement("div");
  thumb.className = "thumb";
  thumb.style.cssText = thumbStyle(kind);
  const code = document.createElement("span");
  code.className = "code";
  code.textContent = typeCode(msg);
  thumb.appendChild(code);
  if (msg.has_thumb) {
    const img = document.createElement("img");
    img.loading = "lazy";
    img.src = api.thumbUrl(msg.chat_id, msg.message_id);
    img.alt = "";
    // Keep the thumbnail from starting a native image drag — the drag must
    // originate from the item so every file type carries the folder payload.
    img.draggable = false;
    img.onerror = () => img.remove();
    thumb.appendChild(img);
  }
  if (kind === "video") {
    const play = document.createElement("div");
    play.className = "play";
    play.appendChild(document.createElement("i"));
    thumb.appendChild(play);
  }

  const meta = document.createElement("div");
  meta.className = "meta";
  const fn = document.createElement("div");
  fn.className = "fn";
  fn.textContent = displayName(msg);
  const fm = document.createElement("div");
  fm.className = "fm";
  fm.textContent = formatMeta(msg);
  meta.append(fn, fm);

  item.append(thumb, meta);

  item.addEventListener("click", (ev) => onItemClick(ev, item, msg));
  item.addEventListener("dblclick", () => openFile(msg));
  item.addEventListener("contextmenu", (ev) => showItemContext(ev, msg, source));
  item.addEventListener("dragstart", (ev) => {
    ev.dataTransfer.effectAllowed = "copy";
    const key = `${msg.chat_id}:${msg.message_id}`;
    const payload = { source };
    if (source === "folder" && state.view && state.view.kind === "folder") {
      payload.folderId = state.view.id;
    }
    // Drag the whole multi-selection when the grabbed item is part of it;
    // otherwise just the grabbed item.
    if (state.selection.size > 1 && state.selection.has(key)) {
      payload.items = state.items
        .filter((m) => state.selection.has(`${m.chat_id}:${m.message_id}`))
        .map((m) => ({ chat_id: m.chat_id, message_id: m.message_id }));
    } else {
      payload.chat_id = msg.chat_id;
      payload.message_id = msg.message_id;
    }
    ev.dataTransfer.setData("application/json", JSON.stringify(payload));
  });
  return item;
}

export function displayName(msg) {
  return msg.file_name || (msg.text ? truncate(msg.text, 60) : "(unnamed)");
}

function formatMeta(msg) {
  const parts = [typeCode(msg)];
  if (msg.size) parts.push(humanSize(msg.size));
  return parts.join(" · ");
}

function mediaKind(msg) {
  const mime = msg.mime_type || "";
  if (mime.startsWith("image/")) return "img";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  if (mime === "application/pdf") return "pdf";
  if (mime.includes("zip") || mime.includes("compress")) return "zip";
  return "doc";
}

const KIND_HUE = { img: [200, 18], video: [262, 20], pdf: [8, 30], audio: [150, 22], doc: [42, 26], zip: [280, 16] };

function thumbStyle(kind) {
  const [h, s] = KIND_HUE[kind] || [210, 12];
  return (
    `background:repeating-linear-gradient(135deg,hsla(${h},${s}%,52%,.10) 0 7px,transparent 7px 16px),` +
    `linear-gradient(150deg,hsl(${h},${s}%,15%),hsl(${h},${s + 6}%,9%));`
  );
}

function typeCode(msg) {
  const name = msg.file_name || "";
  const dot = name.lastIndexOf(".");
  if (dot > 0 && dot < name.length - 1) return name.slice(dot + 1, dot + 5).toUpperCase();
  const mime = msg.mime_type || "";
  if (mime.startsWith("image/")) return "IMG";
  if (mime.startsWith("video/")) return "VID";
  if (mime.startsWith("audio/")) return "AUD";
  if (mime === "application/pdf") return "PDF";
  return "BIN";
}

function onItemClick(ev, el, msg) {
  const key = `${msg.chat_id}:${msg.message_id}`;
  if (ev.ctrlKey || ev.metaKey) {
    el.classList.toggle("selected");
    if (state.selection.has(key)) state.selection.delete(key);
    else state.selection.add(key);
  } else {
    $$(".item.selected", $("#view")).forEach((n) => n.classList.remove("selected"));
    state.selection.clear();
    el.classList.add("selected");
    state.selection.add(key);
  }
  updateStatus();
}

function updateStatus(count = state.shownCount, folders = state.shownFolders) {
  state.shownCount = count || 0;
  state.shownFolders = folders || 0;
  const total = state.shownCount + state.shownFolders;
  $("#status-count").textContent = `${total} item${total === 1 ? "" : "s"}`;
  const bytes = state.items.reduce((sum, m) => sum + (m.size || 0), 0);
  $("#status-size").textContent = bytes ? humanSize(bytes) : "";
  const sel = state.selection.size;
  $("#status-selection").hidden = sel === 0;
  $("#status-selection-sep").hidden = sel === 0;
  $("#status-selection").textContent = sel ? `${sel} selected` : "";
}
