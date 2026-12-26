import { api } from "/scripts/api.js";
import { CorbulaGraph } from "/scripts/graph.js";
import {
  $, $$, state, toast, FOLDER_DEFAULT_COLOR, humanSize, truncate, GRAPH_POS_KEY, FOLDER_SVG, FOLDER_UPLOAD_SVG,
  SORT_KEY, SORT_DIR_KEY, defaultSortDir, normalizeSortOrder, normalizeSortDir, writeStorage,
  computeRangeSelection, topLevelSelectedFolders,
} from "/scripts/core.js";
import {
  onGraphZoom, onGraphPan, navigate, configureZoomSlider, updateSaveSmartButton,
} from "/scripts/navigation.js";
import { channelColor, clearSidebarSelection } from "/scripts/sidebar.js";
import { openFile } from "/scripts/viewer.js";
import { recordLinkHistory } from "/scripts/history.js";
import {
  showItemContext, showFolderTileContext, showLocalFileContext, onDropOnFolder,
  showFolderJumpMenu,
} from "/scripts/contextmenu.js";
import { renderInspector } from "/scripts/inspector.js";

export { computeRangeSelection };

/* -------- Content view -------- */
let renderSeq = 0;
let contentSession = 0;
let brokenCleanupBusy = false;
let folderRefreshBusy = false;

export function nextRenderSeq() {
  return ++renderSeq;
}

export function currentRenderSeq() {
  return renderSeq;
}

export function resetContentSession() {
  contentSession++;
}

export function isFolderOpBusy() {
  return brokenCleanupBusy || folderRefreshBusy;
}

export async function renderView({ deferSearch = false } = {}) {
  const seq = ++renderSeq;
  const v = $("#view");
  const isHome = !!state.view && state.view.kind === "place" && state.view.id === "home";
  const keepHomeGraph = isHome && state.graph != null && v.classList.contains("view-home");
  if (!keepHomeGraph) {
    if (state.graph) {
      state.graph.destroy();
      state.graph = null;
    }
    v.classList.remove("view-home");
    v.replaceChildren();
  }
  $("#empty").hidden = true;
  state.items = [];
  state.itemsSig = "";
  state.searchFolders.clear();
  state.missingItems = [];
  state.missingSig = "";
  if (
    state.pendingReveal &&
    (!state.view || state.view.kind !== "folder" || state.view.id !== state.pendingReveal.folderId)
  ) {
    state.pendingReveal = null;
  }
  state.feed = null;
  state.source = state.view ? state.view.kind : "";
  state.detailsHasExtra = false;
  syncDetailsHeader({ visible: false });
  renderBrokenBanner();
  updateToolbar();
  if (!keepHomeGraph) updateStatus(0, 0, 0);
  renderInspector();

  if (!state.view) return;
  if (isHome) {
    await renderHome(seq);
    return;
  }
  if (state.view.kind === "place" && state.view.id === "downloads") {
    await renderDownloads(seq);
    return;
  }
  if (isSearchView()) {
    if (!deferSearch) runLibrarySearch(seq);
    return;
  }
  if (state.view.kind === "smart") {
    await runSmartView(state.view.id, seq);
    return;
  }
  if (state.view.kind === "tag") {
    await runTagView(state.view.id, seq);
    return;
  }

  // Channels page lazily and search the whole channel server-side.
  if (state.view.kind === "chat") {
    startChatFeed(state.search.trim());
    return;
  }

  const folderId = state.view.id;
  const kind = state.view.kind;
  let listing;
  try {
    listing = await api.folders.contents(folderId);
  } catch (e) {
    if (seq === renderSeq) toast(`Failed to load: ${e.message}`);
    return;
  }
  if (seq !== renderSeq || !state.view || state.view.kind !== "folder" || state.view.id !== folderId) {
    return;
  }

  setFolderMissing(listing.missing || []);
  renderItems(listing.items || [], kind);
  applyPendingReveal(folderId);
}

function applyPendingReveal(folderId) {
  const target = state.pendingReveal;
  if (!target || target.folderId !== folderId) return;
  state.pendingReveal = null;
  const tile = $$(".item", $("#view")).find(
    (el) => `${el.dataset.chatId}:${el.dataset.messageId}` === target.key,
  );
  if (!tile) return;
  $$(".item.selected", $("#view")).forEach((n) => {
    n.classList.remove("selected");
    n.removeAttribute("aria-selected");
  });
  state.selection.clear();
  state.selectedFolders.clear();
  clearSidebarSelection({ notify: false });
  tile.classList.add("selected");
  tile.setAttribute("aria-selected", "true");
  state.selection.add(target.key);
  state.selectionAnchor = target.key;
  notifySelectionChanged();
  tile.scrollIntoView?.({ block: "center" });
}

/* -------- Channel feed (paginated + server search) -------- */
export function startChatFeed(search) {
  if (!state.view || state.view.kind !== "chat") return;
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
    // Append in place (preserving scroll) on the default Newest-desc order; any
    // other sort spans all loaded pages and needs a full repaint.
    paintItems(
      from > 0 && state.sort === "Newest" && state.sortDir === "desc"
        ? { append: true, from }
        : {},
    );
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

export function searchParamsFromFilters(filters = state.filters) {
  const f = filters || {};
  const toBytes = (mb) =>
    mb != null && Number.isFinite(mb) && mb >= 0 ? Math.round(mb * 1024 * 1024) : null;
  const out = {
    kind: f.kind || "",
    minSize: toBytes(f.minMB),
    maxSize: toBytes(f.maxMB),
  };
  if (Array.isArray(f.tags) && f.tags.length) {
    out.tags = [...f.tags];
  }
  return out;
}

function filtersSignature(filters = state.filters) {
  const p = searchParamsFromFilters(filters);
  return `${p.kind}|${p.minSize ?? ""}|${p.maxSize ?? ""}|${(p.tags || []).join(",")}`;
}

export function tagsForItem(msg) {
  return state.tagsByItem.get(`${msg.chat_id}:${msg.message_id}`) || [];
}

function populateSearchHits(hits) {
  state.searchFolders = new Map();
  for (const h of hits) {
    const m = h.message;
    state.searchFolders.set(`${m.chat_id}:${m.message_id}`, h.folder_ids || []);
  }
}

export async function runSmartView(viewId, seq = ++renderSeq) {
  if (state.locked) return;
  const sv = (state.smartViews || []).find((v) => v.id === viewId);
  if (!sv) {
    showEmptyState("Smart View removed", "Select another view from the sidebar.");
    updateStatus(0, 0, 0);
    return;
  }
  state.source = "search";
  state.feed = null;
  let res;
  try {
    res = await api.folders.search(sv.query || "", {
      kind: sv.kind || "",
      minSize: sv.min_size ?? null,
      maxSize: sv.max_size ?? null,
      tags: sv.tags || [],
    });
  } catch (e) {
    if (seq === renderSeq) toast(`Failed to load smart view: ${e.message}`);
    return;
  }
  if (seq !== renderSeq || !state.view || state.view.kind !== "smart" || state.view.id !== viewId) {
    return;
  }
  const hits = res?.items || [];
  populateSearchHits(hits);
  renderItems(hits.map((h) => h.message), "search");
}

export async function runTagView(tagName, seq = ++renderSeq) {
  if (state.locked) return;
  state.source = "search";
  state.feed = null;
  let res;
  try {
    res = await api.folders.search("", { tags: [tagName] });
  } catch (e) {
    if (seq === renderSeq) toast(`Failed to load tag: ${e.message}`);
    return;
  }
  if (seq !== renderSeq || !state.view || state.view.kind !== "tag" || state.view.id !== tagName) {
    return;
  }
  const hits = res?.items || [];
  populateSearchHits(hits);
  renderItems(hits.map((h) => h.message), "search");
}

export function foldersForSearchItem(msg, folderById = null) {
  const ids = state.searchFolders.get(`${msg.chat_id}:${msg.message_id}`);
  if (!ids || !ids.length) return [];
  const seen = new Set();
  const out = [];
  for (const id of ids) {
    if (seen.has(id)) continue;
    seen.add(id);
    const folder = folderById ? folderById.get(id) : state.folders.find((f) => f.id === id);
    if (folder) out.push(folder);
  }
  return out;
}

export function openItemInFolder(folder, msg = null) {
  if (!folder) return;
  state.pendingReveal = msg
    ? { folderId: folder.id, key: `${msg.chat_id}:${msg.message_id}` }
    : null;
  navigate({ kind: "folder", id: folder.id, title: folder.name });
}

export async function runLibrarySearch(seq = ++renderSeq) {
  if (state.locked) return;
  const q = state.search.trim();
  const params = searchParamsFromFilters(state.filters);
  const fSig = filtersSignature(state.filters);
  state.source = "search";
  state.feed = null;
  if (!q && !filtersActive()) {
    state.items = [];
    state.itemsSig = "";
    state.searchFolders.clear();
    state.detailsHasExtra = false;
    syncDetailsHeader({ visible: false });
    $("#view").replaceChildren();
    showEmptyState(
      "Search your library",
      "Type a name or pick a filter to find bookmarked media.",
    );
    updateStatus(0, 0, 0);
    renderInspector();
    return;
  }
  let res;
  try {
    res = await api.folders.search(q, params);
  } catch (e) {
    if (seq === renderSeq) toast(`Search failed: ${e.message}`);
    return;
  }
  // Drop a stale response if the user navigated away, kept typing, or changed filters.
  if (
    seq !== renderSeq ||
    !isSearchView() ||
    state.search.trim() !== q ||
    filtersSignature(state.filters) !== fSig
  ) {
    return;
  }
  const hits = res?.items || [];
  populateSearchHits(hits);
  renderItems(hits.map((h) => h.message), "search");
}

/* -------- Broken links inspector & folder refresh -------- */
export function missingSignature(missing) {
  return (missing || []).map((i) => `${i.id}:${i.chat_id}:${i.message_id}`).join(",");
}

export function brokenChannelLabel(chatId) {
  if (state.savedMessages && state.savedMessages.chat_id === chatId) {
    return state.savedMessages.title || "Saved Messages";
  }
  const dialog = state.dialogs.find((d) => d.chat_id === chatId);
  return dialog ? dialog.title : `Channel #${chatId}`;
}

export function setFolderMissing(missing) {
  state.missingItems = Array.isArray(missing) ? missing : [];
  state.missingSig = missingSignature(state.missingItems);
  renderBrokenBanner();
}

export function renderBrokenBanner() {
  const banner = $("#broken-banner");
  const details = $("#broken-details");
  const toggle = $("#broken-details-toggle");
  const cleanupBtn = $("#broken-cleanup");
  if (!banner || !details) return;
  const active = state.view?.kind === "folder" && state.missingItems.length > 0;
  if (!active) {
    banner.hidden = true;
    details.hidden = true;
    details.replaceChildren();
    toggle?.setAttribute("aria-expanded", "false");
    return;
  }
  const n = state.missingItems.length;
  $("#broken-banner-text").textContent =
    n === 1
      ? "1 bookmark points to a message deleted on Telegram."
      : `${n} bookmarks point to messages deleted on Telegram.`;
  banner.hidden = false;
  if (cleanupBtn) cleanupBtn.disabled = isFolderOpBusy();
  if (!details.hidden) populateBrokenDetails();
}

function populateBrokenDetails() {
  const details = $("#broken-details");
  if (!details) return;
  const frag = document.createDocumentFragment();
  for (const item of state.missingItems) {
    const row = document.createElement("div");
    row.className = "broken-row";
    const chat = document.createElement("span");
    chat.className = "broken-row-chat";
    chat.textContent = brokenChannelLabel(item.chat_id);
    const id = document.createElement("span");
    id.className = "broken-row-id mono";
    id.textContent = `msg #${item.message_id}`;
    const btn = document.createElement("button");
    btn.className = "broken-row-remove";
    btn.type = "button";
    btn.textContent = "Remove";
    btn.disabled = isFolderOpBusy();
    btn.addEventListener("click", () => cleanupBrokenItems([item]));
    row.append(chat, id, btn);
    frag.appendChild(row);
  }
  details.replaceChildren(frag);
}

export function toggleBrokenDetails() {
  const details = $("#broken-details");
  const toggle = $("#broken-details-toggle");
  if (!details || !state.missingItems.length) return;
  const opening = details.hidden;
  details.hidden = !opening;
  toggle?.setAttribute("aria-expanded", opening ? "true" : "false");
  if (opening) populateBrokenDetails();
  else details.replaceChildren();
}

export async function cleanupBrokenItems(subset = null) {
  if (
    state.locked ||
    brokenCleanupBusy ||
    folderRefreshBusy ||
    !state.view ||
    state.view.kind !== "folder"
  ) {
    return;
  }
  const targets = Array.isArray(subset) ? [...subset] : [...state.missingItems];
  if (!targets.length) return;
  const folderId = state.view.id;
  const seq = renderSeq;
  const session = contentSession;
  brokenCleanupBusy = true;
  renderBrokenBanner();

  const changes = [];
  const removedKeys = new Set();
  let failed = 0;
  let lastErr = null;
  try {
    if (targets.length > 1 && api.folders.bulkUnlink) {
      for (let offset = 0; offset < targets.length; offset += 2000) {
        if (state.locked || session !== contentSession) break;
        const batch = targets.slice(offset, offset + 2000);
        try {
          const res = await api.folders.bulkUnlink(
            folderId,
            batch.map((item) => ({ chat_id: item.chat_id, message_id: item.message_id })),
          );
          for (const it of res?.affected || []) {
            changes.push({
              op: "unlink",
              folderId,
              chatId: it.chat_id,
              messageId: it.message_id,
            });
          }
          for (const item of batch) {
            removedKeys.add(`${item.chat_id}:${item.message_id}`);
          }
        } catch (e) {
          if (e && e.status === 404) {
            for (const item of batch) {
              removedKeys.add(`${item.chat_id}:${item.message_id}`);
            }
          } else {
            failed += batch.length;
            lastErr = e;
            if (e && e.status === 423) break;
          }
        }
      }
    } else {
      for (const item of targets) {
        if (state.locked || session !== contentSession) break;
        const key = `${item.chat_id}:${item.message_id}`;
        try {
          await api.folders.removeMessage(folderId, item.chat_id, item.message_id);
          changes.push({
            op: "unlink",
            folderId,
            chatId: item.chat_id,
            messageId: item.message_id,
          });
          removedKeys.add(key);
        } catch (e) {
          if (e && e.status === 404) {
            removedKeys.add(key);
          } else {
            failed += 1;
            lastErr = e;
            if (e && e.status === 423) break;
          }
        }
      }
    }
  } finally {
    brokenCleanupBusy = false;
  }

  if (session !== contentSession) {
    renderBrokenBanner();
    return;
  }

  if (changes.length) {
    recordLinkHistory(
      changes.length === 1
        ? "Remove broken bookmark"
        : `Remove ${changes.length} broken bookmarks`,
      changes,
    );
    refreshHomeIfOpen();
  }

  if (seq === renderSeq && state.view?.kind === "folder" && state.view.id === folderId) {
    if (removedKeys.size > 0) renderSeq++;
    const remaining = state.missingItems.filter(
      (i) => !removedKeys.has(`${i.chat_id}:${i.message_id}`),
    );
    setFolderMissing(remaining);
    if (!state.items.length && !subfoldersForView().length) paintItems();
    else renderInspector();
  } else {
    renderBrokenBanner();
  }

  if (failed > 0 && changes.length > 0) {
    toast(`Removed ${changes.length}, failed ${failed}: ${lastErr?.message || "error"}`);
  } else if (failed > 0) {
    toast(`Failed to remove broken bookmarks: ${lastErr?.message || "error"}`);
  } else if (changes.length > 0) {
    toast(
      changes.length === 1
        ? "Removed 1 broken bookmark"
        : `Removed ${changes.length} broken bookmarks`,
    );
  } else if (removedKeys.size > 0) {
    toast("Broken bookmarks already removed");
  }
}

export async function refreshCurrentFolder() {
  if (
    state.locked ||
    folderRefreshBusy ||
    brokenCleanupBusy ||
    !state.view ||
    state.view.kind !== "folder"
  ) {
    return;
  }
  const folderId = state.view.id;
  const seq = ++renderSeq;
  const btn = $("#refresh-folder");
  folderRefreshBusy = true;
  if (btn) btn.disabled = true;
  renderBrokenBanner();
  try {
    const listing = await api.folders.contents(folderId, true);
    if (
      state.locked ||
      seq !== renderSeq ||
      !state.view ||
      state.view.kind !== "folder" ||
      state.view.id !== folderId
    ) {
      return;
    }
    const missing = listing.missing || [];
    state.selection.clear();
    state.selectedFolders.clear();
    state.selectionAnchor = null;
    setFolderMissing(missing);
    renderItems(listing.items || [], "folder");
    toast(
      missing.length
        ? `Found ${missing.length} broken bookmark${missing.length === 1 ? "" : "s"}`
        : "Folder verified",
    );
  } catch (e) {
    if (seq === renderSeq) toast(`Refresh failed: ${e.message}`);
  } finally {
    folderRefreshBusy = false;
    if (btn) btn.disabled = false;
    renderBrokenBanner();
  }
}

/* -------- Home graph -------- */
async function renderHome(seq) {
  const v = $("#view");
  v.classList.add("view-home");
  const data = await buildGraphData();
  if (seq !== renderSeq || !state.view || state.view.kind !== "place" || state.view.id !== "home") {
    return;
  }
  if (state.graph) {
    state.graph.destroy();
    state.graph = null;
  }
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

export async function buildGraphData() {
  const nodes = [];
  const links = [];

  // Single batched request for all folder counts and byte volumes.
  const statsById = new Map();
  if (state.folders.length) {
    try {
      const res = await api.folders.stats();
      for (const s of res?.folders || []) {
        statsById.set(s.folder_id, { bytes: s.bytes || 0, count: s.count || 0 });
      }
    } catch {
      // Fall back to empty volumes so Home still renders on transient errors.
    }
  }
  state.folders.forEach((f) => {
    const { bytes, count } = statsById.get(f.id) || { bytes: 0, count: 0 };
    nodes.push({
      id: `f${f.id}`,
      label: f.name,
      type: "folder",
      color: f.color || FOLDER_DEFAULT_COLOR,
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

export function refreshSearchIfOpen() {
  if (isSearchView() && (state.search.trim() || filtersActive())) {
    runLibrarySearch();
  } else if (state.view && state.view.kind === "smart") {
    void runSmartView(state.view.id);
  } else if (state.view && state.view.kind === "tag") {
    void runTagView(state.view.id);
  }
}

// Redraw the open folder's subfolder tiles + media items from memory (no
// refetch) when the folder tree changed, so subfolders appear/update at once.
export function repaintFolderView() {
  if (state.view && state.view.kind === "folder") paintItems();
  else if (isSearchView() && (state.search.trim() || filtersActive())) paintItems();
}

export function updateToolbar() {
  const view = state.view;
  const isHome = !!view && view.kind === "place" && view.id === "home";
  $("#view-title").textContent = view ? view.title : "";
  $("#view-subtitle").textContent = view ? locationSubtitle(view) : "";
  const isFolder = !!view && view.kind === "folder";
  $("#refresh-folder").hidden = !isFolder;
  $("#upload-here").hidden = !isFolder;
  let placeholder = "Search all bookmarks";
  if (view && view.kind === "chat") placeholder = "Search this channel";
  else if (view && view.kind === "place" && view.id === "downloads") {
    placeholder = "Search downloads";
  }
  const searchEl = $("#search");
  searchEl.placeholder = placeholder;
  searchEl.setAttribute("aria-label", placeholder);
  $("#sort-chip").hidden = isHome;
  $("#filter-wrap").hidden = isHome;
  markFilterChip();
  updateSaveSmartButton();
  $("#sort-label").textContent = formatSortLabel();
  configureZoomSlider();
}

export function formatSortLabel(sort = state.sort, dir = state.sortDir) {
  const order = normalizeSortOrder(sort);
  const direction = normalizeSortDir(dir, order);
  return `${order} ${direction === "asc" ? "↑" : "↓"}`;
}

export function toggleColumnSort(order) {
  const normalized = normalizeSortOrder(order);
  if (state.sort === normalized) {
    state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
  } else {
    state.sort = normalized;
    state.sortDir = defaultSortDir(normalized);
  }
  writeStorage(SORT_KEY, state.sort);
  writeStorage(SORT_DIR_KEY, state.sortDir);
  const label = $("#sort-label");
  if (label) label.textContent = formatSortLabel();
  paintItems();
}

const DETAILS_COLUMNS = [
  { key: "Name", label: "Name", cls: "dh-name" },
  { key: "Type", label: "Type", cls: "dh-type" },
  { key: "Size", label: "Size", cls: "dh-size dh-right" },
  { key: "Newest", label: "Date", cls: "dh-date dh-right" },
];

export function syncDetailsHeader({ visible = null } = {}) {
  const head = $("#details-head");
  const v = $("#view");
  const isHome = !!state.view && state.view.kind === "place" && state.view.id === "home";
  const hasContent = state.shownCount + state.shownFolders > 0;
  const show =
    state.viewMode === "details" &&
    !isHome &&
    (visible === null ? hasContent && ($("#empty")?.hidden ?? true) : !!visible);
  const extra = show && !!state.detailsHasExtra;
  if (v) v.classList.toggle("details-has-extra", extra);
  const contentEl = head?.parentElement;
  if (contentEl) {
    if (show) {
      contentEl.setAttribute("role", "grid");
      contentEl.setAttribute("aria-label", "Files");
    } else {
      contentEl.removeAttribute("role");
      contentEl.removeAttribute("aria-label");
    }
  }
  if (!head) return;
  head.classList.toggle("details-has-extra", extra);
  if (!show) {
    head.hidden = true;
    head.replaceChildren();
    return;
  }
  const activeSort = normalizeSortOrder(state.sort);
  const activeDir = normalizeSortDir(state.sortDir, activeSort);
  const cells = DETAILS_COLUMNS.map((col) => {
    const cell = document.createElement("div");
    cell.className = `dh-cell ${col.cls}`;
    cell.setAttribute("role", "columnheader");
    const active = activeSort === col.key;
    cell.setAttribute("aria-sort", active ? (activeDir === "asc" ? "ascending" : "descending") : "none");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "dh-btn" + (active ? " active" : "");
    btn.dataset.sortCol = col.key;
    const text = document.createElement("span");
    text.textContent = col.label;
    const arrow = document.createElement("span");
    arrow.className = "dh-arrow";
    arrow.setAttribute("aria-hidden", "true");
    arrow.textContent = active ? (activeDir === "asc" ? "▲" : "▼") : "";
    btn.append(text, arrow);
    btn.addEventListener("click", () => toggleColumnSort(col.key));
    cell.appendChild(btn);
    return cell;
  });
  if (extra) {
    const cell = document.createElement("div");
    cell.className = "dh-cell dh-extra";
    cell.setAttribute("role", "columnheader");
    const label = document.createElement("span");
    label.className = "dh-static";
    label.textContent = state.source === "search" ? "Folders / Tags" : "Tags";
    cell.appendChild(label);
    cells.push(cell);
  }
  head.replaceChildren(...cells);
  head.hidden = false;
}

function locationSubtitle(view) {
  if (view.kind === "place" && view.id === "home") return "· library map";
  if (view.kind === "place" && view.id === "search") return "· all bookmarks · media only";
  if (view.kind === "smart") return "· smart view · live filter";
  if (view.kind === "tag") return "· local tag · media only";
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
  // The append fast-path assumes Newest-desc server order with no active filter.
  if (append && (filtersActive() || state.sort !== "Newest" || state.sortDir !== "desc")) {
    append = false;
    from = 0;
  }
  const v = $("#view");
  // Subfolders live inside their parent folder, like a normal file manager.
  const folders = append ? [] : subfoldersForView();
  const shown = append ? state.items : sortItems(filterItems(state.items));
  if (!append) v.replaceChildren();
  if (!folders.length && !shown.length) {
    if (!append) {
      state.selection.clear();
      state.selectedFolders.clear();
      state.selectionAnchor = null;
    }
    state.detailsHasExtra = false;
    syncDetailsHeader({ visible: false });
    if (isSearchView() && !state.search.trim() && !filtersActive())
      showEmptyState(
        "Search your library",
        "Type a name or pick a filter to find bookmarked media.",
      );
    else if (state.search.trim() || filtersActive())
      showEmptyState("No matches", "Nothing here matches your search or filters.");
    else if (state.view && state.view.kind === "smart")
      showEmptyState("No matches", "Nothing matches this smart view yet.");
    else if (state.view && state.view.kind === "tag")
      showEmptyState("No tagged items", "No media carries this tag yet.");
    else if (state.view && state.view.kind === "folder" && state.missingItems.length > 0)
      showEmptyState("No available media", "All bookmarks in this folder point to deleted messages.");
    else showEmptyState("Folder is Empty", "No media in this location.");
    updateStatus(0, 0, 0);
    renderInspector();
    return;
  }
  if (!append && (state.selection.size > 0 || state.selectedFolders.size > 0 || state.selectionAnchor != null)) {
    const shownKeys = new Set(shown.map((m) => `${m.chat_id}:${m.message_id}`));
    const folderIds = new Set(folders.map((f) => f.id));
    for (const k of [...state.selection]) {
      if (!shownKeys.has(k)) state.selection.delete(k);
    }
    for (const id of [...state.selectedFolders]) {
      if (!folderIds.has(id)) state.selectedFolders.delete(id);
    }
    if (state.selectionAnchor != null) {
      const anchorLive = state.selectionAnchor.startsWith("f:")
        ? folderIds.has(Number(state.selectionAnchor.slice(2)))
        : shownKeys.has(state.selectionAnchor);
      if (!anchorLive) state.selectionAnchor = null;
    }
  }
  $("#empty").hidden = true;
  const slice = append ? shown.slice(from) : shown;
  const hasExtra =
    (state.source === "search" && shown.length > 0) ||
    (append && state.detailsHasExtra) ||
    slice.some((m) => tagsForItem(m).length > 0);
  state.detailsHasExtra = hasExtra;
  const folderById =
    state.source === "search" && state.folders.length
      ? new Map(state.folders.map((f) => [f.id, f]))
      : null;
  const frag = document.createDocumentFragment();
  for (const f of folders) frag.appendChild(buildFolderTile(f));
  for (const m of slice) {
    frag.appendChild(buildItem(m, state.source, folderById));
  }
  v.appendChild(frag);
  const bytes = shown.reduce((sum, m) => sum + (m.size || 0), 0);
  updateStatus(shown.length, folders.length, bytes);
  syncDetailsHeader({ visible: true });
  renderInspector();
}

export function normalizeSearch(text) {
  return String(text || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase();
}

export function matchesSearchTokens(haystack, query) {
  const tokens = normalizeSearch(query).trim().split(/\s+/).filter(Boolean);
  if (!tokens.length) return true;
  const target = normalizeSearch(haystack);
  return tokens.every((tok) => target.includes(tok));
}

function folderPathLabel(folder, byId) {
  const parts = [];
  const visited = new Set();
  let cur = folder;
  while (cur && !visited.has(cur.id)) {
    visited.add(cur.id);
    if (cur.name) parts.push(cur.name);
    cur = cur.parent_id != null ? byId.get(cur.parent_id) : null;
  }
  return parts.reverse().join(" ");
}

// Child folders of the open bookmark folder, or matching virtual folders across
// the whole library during a text-only Search.
function subfoldersForView() {
  if (!state.view) return [];
  if (isSearchView()) {
    const q = state.search.trim();
    if (!q || filtersActive()) return [];
    const byId = new Map(state.folders.map((f) => [f.id, f]));
    const mul = state.sort === "Name" && state.sortDir === "desc" ? -1 : 1;
    return state.folders
      .filter((f) => matchesSearchTokens(folderPathLabel(f, byId), q))
      .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" }) * mul);
  }
  if (state.view.kind !== "folder") return [];
  const q = state.search.trim();
  const list = state.folders
    .filter((f) => f.parent_id === state.view.id)
    .filter((f) => matchesSearchTokens(f.name, q));
  if (state.sort === "Name") {
    const mul = state.sortDir === "desc" ? -1 : 1;
    return list.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" }) * mul);
  }
  return list.sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name));
}

function filterItems(items) {
  // Whole-library search applies both q and facets server-side before the limit.
  if (isSearchView()) return items;
  let out = items;
  // Channel feeds are already searched server-side.
  if (!state.feed) {
    const q = state.search.trim();
    if (q) out = out.filter((m) => matchesSearchTokens(`${displayName(m)} ${m.text || ""}`, q));
  }
  return applyFacets(out);
}

export function filtersActive() {
  const f = state.filters;
  return !!(f.kind || f.minMB != null || f.maxMB != null || (f.tags && f.tags.length > 0));
}

function facetKind(msg) {
  const mime = (msg.mime_type || "").toLowerCase();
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
  const reqTags = Array.isArray(f.tags) ? f.tags : [];
  return items.filter((m) => {
    if (f.kind && facetKind(m) !== f.kind) return false;
    const size = m.size || 0;
    if (min != null && size < min) return false;
    if (max != null && size > max) return false;
    if (reqTags.length) {
      const itemTags = new Set(tagsForItem(m));
      if (!reqTags.every((t) => itemTags.has(t))) return false;
    }
    return true;
  });
}

// Mark the toolbar Filter chip active while any facet is set.
export function markFilterChip() {
  $("#filter-chip").classList.toggle("active", filtersActive());
}

export function formatShortDate(iso) {
  if (!iso || typeof iso !== "string") return "—";
  const m = iso.trim().match(/^(\d{4})-(\d{2})-(\d{2})(?:$|T|\s)/);
  if (m) {
    const y = Number(m[1]);
    const mo = Number(m[2]);
    const d = Number(m[3]);
    const dt = new Date(Date.UTC(y, mo - 1, d));
    if (dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d) {
      return `${m[1]}-${m[2]}-${m[3]}`;
    }
    return "—";
  }
  const parsed = new Date(iso);
  return Number.isNaN(parsed.getTime()) ? "—" : parsed.toISOString().slice(0, 10);
}

function itemTimestamp(msg) {
  const raw = msg?.date_iso || msg?.mtime_iso;
  if (!raw || typeof raw !== "string") return Number.NaN;
  const trimmed = raw.trim();
  const m = trimmed.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (m) {
    const y = Number(m[1]);
    const mo = Number(m[2]);
    const d = Number(m[3]);
    const dt = new Date(Date.UTC(y, mo - 1, d));
    if (dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d) {
      return dt.getTime();
    }
    return Number.NaN;
  }
  return Date.parse(trimmed);
}

function compareNames(a, b) {
  return displayName(a).localeCompare(displayName(b), undefined, {
    numeric: true,
    sensitivity: "base",
  });
}

export function sortItems(items, sort = state.sort, dir = state.sortDir) {
  const order = normalizeSortOrder(sort);
  const direction = normalizeSortDir(dir, order);
  const mul = direction === "asc" ? 1 : -1;
  const out = [...items];
  if (order === "Name") {
    return out.sort((a, b) => compareNames(a, b) * mul || (a.message_id || 0) - (b.message_id || 0));
  }
  if (order === "Size") {
    return out.sort((a, b) => ((a.size || 0) - (b.size || 0)) * mul || compareNames(a, b));
  }
  if (order === "Type") {
    return out.sort((a, b) => {
      const cmp =
        typeCode(a).localeCompare(typeCode(b)) ||
        (a.mime_type || "").toLowerCase().localeCompare((b.mime_type || "").toLowerCase());
      return cmp !== 0 ? cmp * mul : compareNames(a, b);
    });
  }
  // Newest / Date: items without a valid timestamp always sort to the end.
  return out.sort((a, b) => {
    const ta = itemTimestamp(a);
    const tb = itemTimestamp(b);
    const aValid = Number.isFinite(ta);
    const bValid = Number.isFinite(tb);
    if (aValid && bValid) {
      if (ta !== tb) return (ta - tb) * mul;
      return ((a.message_id || 0) - (b.message_id || 0)) * mul;
    }
    if (aValid !== bValid) return aValid ? -1 : 1;
    return 0;
  });
}

function makeDetailsCells(typeText, sizeText, dateText) {
  const colType = document.createElement("span");
  colType.className = "col-cell col-type";
  const badge = document.createElement("span");
  badge.className = "col-type-badge mono";
  badge.textContent = typeText;
  colType.appendChild(badge);

  const colSize = document.createElement("span");
  colSize.className = "col-cell col-size mono";
  colSize.textContent = sizeText;

  const colDate = document.createElement("span");
  colDate.className = "col-cell col-date mono";
  colDate.textContent = dateText;

  return [colType, colSize, colDate];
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
  if (state.selectedFolders.has(folder.id)) {
    item.classList.add("selected");
    item.setAttribute("aria-selected", "true");
  }

  const thumb = document.createElement("div");
  thumb.className = "thumb folder-thumb thumb-folder";
  const glyph = document.createElement("span");
  glyph.className = "folder-glyph";
  glyph.innerHTML = folder.upload_chat_id ? FOLDER_UPLOAD_SVG : FOLDER_SVG;
  glyph.style.color = folder.color || FOLDER_DEFAULT_COLOR;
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

  item.append(thumb, meta, ...makeDetailsCells("DIR", "—", "—"));

  const open = () => navigate({ kind: "folder", id: folder.id, title: folder.name });
  item.addEventListener("click", (ev) => onTileClick(ev, item, `f:${folder.id}`));
  item.addEventListener("dblclick", open);
  item.addEventListener("contextmenu", (ev) => showFolderTileContext(ev, folder, state.source));
  item.addEventListener("dragstart", (ev) => {
    ev.stopPropagation();
    const inSel = state.selectedFolders.has(folder.id);
    ev.dataTransfer.effectAllowed = inSel && state.selection.size > 0 ? "copyMove" : "move";
    if (inSel && state.selectedFolders.size > 1) {
      const topIds = topLevelSelectedFolders(state.selectedFolders);
      ev.dataTransfer.setData("text/x-folders", JSON.stringify(topIds));
    }
    ev.dataTransfer.setData("text/x-folder", String(folder.id));
    if (inSel && state.selection.size > 0) {
      const payload = {
        source: state.source,
        items: state.items
          .filter((m) => state.selection.has(`${m.chat_id}:${m.message_id}`))
          .map((m) => ({ chat_id: m.chat_id, message_id: m.message_id })),
      };
      if (state.source === "folder" && state.view?.kind === "folder") {
        payload.folderId = state.view.id;
      }
      if (payload.items.length) {
        ev.dataTransfer.setData("application/json", JSON.stringify(payload));
      }
    }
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

async function renderDownloads(seq) {
  let files = [];
  try {
    files = await api.downloads.files();
  } catch (e) {
    if (seq === renderSeq) toast(`Failed to load downloads: ${e.message}`);
    return;
  }
  if (
    seq !== renderSeq ||
    !state.view ||
    state.view.kind !== "place" ||
    state.view.id !== "downloads"
  ) {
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
  state.detailsHasExtra = false;
  if (state.selectedLocalFile && !shown.some((f) => f.name === state.selectedLocalFile)) {
    state.selectedLocalFile = null;
  }
  if (!shown.length) {
    syncDetailsHeader({ visible: false });
    if (state.search.trim() || filtersActive()) {
      showEmptyState("No matches", "Nothing here matches your search or filters.");
    } else {
      showEmptyState("No downloads yet", "Files you download with Corbula appear here.");
    }
    updateStatus(0, 0, 0);
    renderInspector();
    return;
  }
  $("#empty").hidden = true;
  const frag = document.createDocumentFragment();
  for (const f of shown) frag.appendChild(buildLocalFileTile(f));
  v.appendChild(frag);
  const bytes = shown.reduce((sum, f) => sum + (f.size || 0), 0);
  updateStatus(shown.length, 0, bytes);
  syncDetailsHeader({ visible: true });
  renderInspector();
}

function onLocalFileClick(el, file) {
  clearSidebarSelection({ notify: false });
  state.selection.clear();
  state.selectedFolders.clear();
  state.selectionAnchor = null;
  $$(".item.selected", $("#view")).forEach((n) => {
    n.classList.remove("selected");
    n.removeAttribute("aria-selected");
  });
  el.classList.add("selected");
  el.setAttribute("aria-selected", "true");
  state.selectedLocalFile = file.name;
  notifySelectionChanged();
}

function buildLocalFileTile(file) {
  const item = document.createElement("div");
  item.className = "item";
  item.dataset.localName = file.name;
  item.title = file.name;
  if (state.selectedLocalFile === file.name) {
    item.classList.add("selected");
    item.setAttribute("aria-selected", "true");
  }

  const kind = mediaKind(file);
  const type = typeCode(file);
  const dateText = formatShortDate(file.mtime_iso);
  const sizeText = file.size != null ? humanSize(file.size) : "—";
  const thumb = document.createElement("div");
  thumb.className = `thumb thumb-${kind}`;
  thumb.appendChild(makeMimeIcon(kind));
  const code = document.createElement("span");
  code.className = "code";
  code.textContent = type;
  thumb.appendChild(code);

  const meta = document.createElement("div");
  meta.className = "meta";
  const fn = document.createElement("div");
  fn.className = "fn";
  fn.textContent = file.name;
  const fm = document.createElement("div");
  fm.className = "fm";
  const parts = [type, sizeText];
  if (dateText !== "—") parts.push(dateText);
  fm.textContent = parts.join(" · ");
  meta.append(fn, fm);

  item.append(thumb, meta, ...makeDetailsCells(type, sizeText, dateText));
  item.addEventListener("click", () => onLocalFileClick(item, file));
  item.addEventListener("dblclick", () => {
    api.downloads.openLocal(file.name).catch((e) => toast(`Open failed: ${e.message}`));
  });
  item.addEventListener("contextmenu", (ev) => showLocalFileContext(ev, file));
  return item;
}

function buildItem(msg, source, folderById = null) {
  const item = document.createElement("div");
  item.className = "item";
  item.draggable = true;
  item.dataset.chatId = msg.chat_id;
  item.dataset.messageId = msg.message_id;
  item.title = displayName(msg);
  if (state.selection.has(`${msg.chat_id}:${msg.message_id}`)) {
    item.classList.add("selected");
    item.setAttribute("aria-selected", "true");
  }

  const kind = mediaKind(msg);
  const type = typeCode(msg);
  const sizeText = msg.size ? humanSize(msg.size) : "—";
  const dateText = formatShortDate(msg.date_iso);
  const thumb = document.createElement("div");
  thumb.className = `thumb thumb-${kind}`;
  thumb.appendChild(makeMimeIcon(kind));
  const code = document.createElement("span");
  code.className = "code";
  code.textContent = type;
  thumb.appendChild(code);
  if (msg.has_thumb) {
    const img = document.createElement("img");
    img.loading = "lazy";
    img.decoding = "async";
    img.alt = "";
    // Keep the thumbnail from starting a native image drag — the drag must
    // originate from the item so every file type carries the folder payload.
    img.draggable = false;
    img.onload = () => thumb.classList.add("has-img");
    img.onerror = () => {
      thumb.classList.remove("has-img");
      img.remove();
    };
    img.src = api.thumbUrl(msg.chat_id, msg.message_id);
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

  if (source === "search") {
    const folders = foldersForSearchItem(msg, folderById);
    if (folders.length) {
      item.classList.add("has-folders");
      const pills = document.createElement("div");
      pills.className = "item-folders";
      const shownFolders = folders.slice(0, 2);
      for (const f of shownFolders) {
        const pill = document.createElement("button");
        pill.className = "folder-pill";
        pill.type = "button";
        pill.title = `Show in “${f.name}”`;
        const dot = document.createElement("span");
        dot.className = "folder-pill-dot";
        dot.style.background = f.color || FOLDER_DEFAULT_COLOR;
        const name = document.createElement("span");
        name.className = "folder-pill-name";
        name.textContent = f.name;
        pill.append(dot, name);
        pill.addEventListener("click", (ev) => {
          ev.stopPropagation();
          openItemInFolder(f, msg);
        });
        pill.addEventListener("dblclick", (ev) => ev.stopPropagation());
        pills.appendChild(pill);
      }
      if (folders.length > shownFolders.length) {
        const more = document.createElement("button");
        more.className = "folder-pill";
        more.type = "button";
        more.title = "Show in folder…";
        more.textContent = `+${folders.length - shownFolders.length}`;
        more.addEventListener("click", (ev) => showFolderJumpMenu(ev, msg, folders));
        more.addEventListener("dblclick", (ev) => ev.stopPropagation());
        pills.appendChild(more);
      }
      meta.appendChild(pills);
    }
  }

  const itemTags = tagsForItem(msg);
  if (itemTags.length) {
    item.classList.add("has-tags");
    const tagRow = document.createElement("div");
    tagRow.className = "item-tags";
    const shownTags = itemTags.slice(0, 3);
    for (const tag of shownTags) {
      const pill = document.createElement("button");
      pill.className = "tag-pill";
      pill.type = "button";
      pill.textContent = `#${tag}`;
      pill.title = `Show items tagged #${tag}`;
      pill.addEventListener("click", (ev) => {
        ev.stopPropagation();
        navigate({ kind: "tag", id: tag, title: `#${tag}` });
      });
      pill.addEventListener("dblclick", (ev) => ev.stopPropagation());
      tagRow.appendChild(pill);
    }
    if (itemTags.length > shownTags.length) {
      const more = document.createElement("span");
      more.className = "tag-pill";
      more.textContent = `+${itemTags.length - shownTags.length}`;
      more.title = itemTags.slice(shownTags.length).map((t) => `#${t}`).join(" ");
      tagRow.appendChild(more);
    }
    meta.appendChild(tagRow);
  }

  item.append(thumb, meta, ...makeDetailsCells(type, sizeText, dateText));

  item.addEventListener("click", (ev) => onTileClick(ev, item, `${msg.chat_id}:${msg.message_id}`));
  item.addEventListener("dblclick", () => openFile(msg));
  item.addEventListener("contextmenu", (ev) => showItemContext(ev, msg, source));
  item.addEventListener("dragstart", (ev) => {
    const key = `${msg.chat_id}:${msg.message_id}`;
    const hasMixedFolders = state.selection.has(key) && state.selectedFolders.size > 0;
    ev.dataTransfer.effectAllowed = hasMixedFolders || source === "folder" ? "copyMove" : "copy";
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
    if (state.selection.has(key) && state.selectedFolders.size > 0) {
      const topIds = topLevelSelectedFolders(state.selectedFolders);
      if (topIds.length) {
        ev.dataTransfer.setData("text/x-folders", JSON.stringify(topIds));
        ev.dataTransfer.setData("text/x-folder", String(topIds[0]));
      }
    }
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

export function mediaKind(msg) {
  const mime = msg.mime_type || "";
  if (mime.startsWith("image/")) return "img";
  if (mime.startsWith("video/")) return "video";
  if (mime.startsWith("audio/")) return "audio";
  if (mime === "application/pdf") return "pdf";
  if (mime.includes("zip") || mime.includes("compress")) return "zip";
  return "doc";
}

const SVG_NS = "http://www.w3.org/2000/svg";

function svgNode(tag, attrs = {}) {
  const el = document.createElementNS
    ? document.createElementNS(SVG_NS, tag)
    : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

export function makeMimeIcon(kind) {
  const svg = svgNode("svg", {
    viewBox: "0 0 24 24",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "1.65",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true",
    class: `mime-icon mime-${kind}`,
  });
  switch (kind) {
    case "img":
      svg.append(
        svgNode("rect", { x: 3, y: 4, width: 18, height: 16, rx: 1 }),
        svgNode("circle", { cx: 8.5, cy: 9.5, r: 1.5 }),
        svgNode("path", { d: "m21 15-4.5-4.5L6 20" }),
      );
      break;
    case "video":
      svg.append(
        svgNode("rect", { x: 3, y: 5, width: 18, height: 14, rx: 1 }),
        svgNode("path", { d: "m10 9.5 5 2.5-5 2.5z", fill: "currentColor" }),
      );
      break;
    case "audio":
      svg.append(
        svgNode("path", { d: "M9 18V6l11-2v12" }),
        svgNode("circle", { cx: 6.5, cy: 18, r: 2.5 }),
        svgNode("circle", { cx: 17.5, cy: 16, r: 2.5 }),
      );
      break;
    case "pdf":
      svg.append(
        svgNode("path", { d: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" }),
        svgNode("path", { d: "M14 3v5h5M8.5 14.5h7M8.5 17.5h4.5" }),
      );
      break;
    case "zip":
      svg.append(
        svgNode("rect", { x: 4, y: 4, width: 16, height: 16, rx: 1 }),
        svgNode("path", { d: "M12 4v16M10 8h4M10 12h4M10 16h4" }),
      );
      break;
    default:
      svg.append(
        svgNode("path", { d: "M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" }),
        svgNode("path", { d: "M14 3v5h5M8.5 13h7M8.5 16.5h5" }),
      );
      break;
  }
  return svg;
}

export function typeCode(msg) {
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

function tileKey(el) {
  if (!el || !el.dataset) return null;
  if (el.dataset.folderId != null && el.dataset.folderId !== "") {
    return `f:${el.dataset.folderId}`;
  }
  if (el.dataset.chatId != null && el.dataset.messageId != null) {
    return `${el.dataset.chatId}:${el.dataset.messageId}`;
  }
  return null;
}

function selectableViewTiles() {
  return $$(".item", $("#view")).filter((el) => tileKey(el) !== null);
}

function currentViewSelectionKeys() {
  const keys = new Set(state.selection);
  for (const id of state.selectedFolders) keys.add(`f:${id}`);
  return keys;
}

function applyViewSelectionKeys(keySet, tiles) {
  const nextFiles = new Set();
  const nextFolders = new Set();
  for (const k of keySet) {
    if (k.startsWith("f:")) {
      const id = Number(k.slice(2));
      if (Number.isInteger(id)) nextFolders.add(id);
    } else {
      nextFiles.add(k);
    }
  }
  state.selection = nextFiles;
  state.selectedFolders = nextFolders;
  for (const n of tiles) {
    const k = tileKey(n);
    const sel = k !== null && keySet.has(k);
    n.classList.toggle("selected", sel);
    if (sel) n.setAttribute("aria-selected", "true");
    else n.removeAttribute("aria-selected");
  }
}

export function clearContentSelection({ notify = true } = {}) {
  const had =
    state.selection.size > 0 ||
    state.selectedFolders.size > 0 ||
    state.selectedLocalFile != null;
  state.selection.clear();
  state.selectedFolders.clear();
  state.selectionAnchor = null;
  state.selectedLocalFile = null;
  $$(".item.selected", $("#view")).forEach((n) => {
    n.classList.remove("selected");
    n.removeAttribute("aria-selected");
  });
  if (notify && had) notifySelectionChanged();
}

function updateSelectionStatus() {
  const viewSel =
    state.selection.size +
    state.selectedFolders.size +
    (state.selectedLocalFile != null ? 1 : 0);
  const sel = viewSel > 0 ? viewSel : state.sidebarSelectedFolders.size;
  const el = $("#status-selection");
  const sep = $("#status-selection-sep");
  if (el) {
    el.hidden = sel === 0;
    el.textContent = sel ? `${sel} selected` : "";
  }
  if (sep) sep.hidden = sel === 0;
}

export function notifySelectionChanged() {
  updateSelectionStatus();
  renderInspector();
}

export function selectAllVisible() {
  const tiles = selectableViewTiles();
  if (!tiles.length) return 0;
  clearSidebarSelection({ notify: false });
  const keys = new Set(tiles.map(tileKey));
  applyViewSelectionKeys(keys, tiles);
  if (state.selectionAnchor == null || !keys.has(state.selectionAnchor)) {
    state.selectionAnchor = tileKey(tiles[0]);
  }
  notifySelectionChanged();
  return tiles.length;
}

function onTileClick(ev, el, key) {
  if (ev && (ev.shiftKey || ev.ctrlKey || ev.metaKey)) ev.preventDefault?.();
  clearSidebarSelection({ notify: false });
  state.selectedLocalFile = null;
  if (ev.shiftKey) {
    const tiles = selectableViewTiles();
    const orderedKeys = tiles.map(tileKey);
    const nextSel = computeRangeSelection(orderedKeys, state.selectionAnchor, key, {
      existing: currentViewSelectionKeys(),
      additive: !!(ev.ctrlKey || ev.metaKey),
    });
    if (state.selectionAnchor == null || !orderedKeys.includes(state.selectionAnchor)) {
      state.selectionAnchor = key;
    }
    applyViewSelectionKeys(nextSel, tiles);
  } else if (ev.ctrlKey || ev.metaKey) {
    let selected;
    if (key.startsWith("f:")) {
      const id = Number(key.slice(2));
      if (state.selectedFolders.has(id)) {
        state.selectedFolders.delete(id);
        selected = false;
      } else {
        state.selectedFolders.add(id);
        selected = true;
      }
    } else if (state.selection.has(key)) {
      state.selection.delete(key);
      selected = false;
    } else {
      state.selection.add(key);
      selected = true;
    }
    el.classList.toggle("selected", selected);
    if (selected) el.setAttribute("aria-selected", "true");
    else el.removeAttribute("aria-selected");
    state.selectionAnchor = state.selection.size + state.selectedFolders.size > 0 ? key : null;
  } else {
    $$(".item.selected", $("#view")).forEach((n) => {
      n.classList.remove("selected");
      n.removeAttribute("aria-selected");
    });
    state.selection.clear();
    state.selectedFolders.clear();
    el.classList.add("selected");
    el.setAttribute("aria-selected", "true");
    if (key.startsWith("f:")) state.selectedFolders.add(Number(key.slice(2)));
    else state.selection.add(key);
    state.selectionAnchor = key;
  }
  notifySelectionChanged();
}

function updateStatus(
  count = state.shownCount,
  folders = state.shownFolders,
  bytes = state.shownBytes,
) {
  state.shownCount = count || 0;
  state.shownFolders = folders || 0;
  state.shownBytes = bytes || 0;
  const total = state.shownCount + state.shownFolders;
  $("#status-count").textContent = `${total} item${total === 1 ? "" : "s"}`;
  $("#status-size").textContent = state.shownBytes ? humanSize(state.shownBytes) : "";
  updateSelectionStatus();
}
