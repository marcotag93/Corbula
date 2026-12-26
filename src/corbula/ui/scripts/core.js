import { ZOOM_MIN, ZOOM_MAX } from "/scripts/graph.js";

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export const VIEW_MODES = ["details", "grid", "list"];
export const DEFAULT_VIEW = "details";
export const VIEW_KEY = "tn:view-mode";
export const SIZE_KEY = "tn:view-size";
export const SORT_ORDERS = ["Newest", "Name", "Size", "Type"];
export const SORT_KEY = "tn:sort-order";
export const SORT_DIR_KEY = "tn:sort-dir";
export const GRAPH_POS_KEY = "tn:graph-pos";
export const GRAPH_ZOOM_KEY = "tn:graph-zoom";
export const GRAPH_PAN_KEY = "tn:graph-pan";
export const SIDEBAR_WIDTH_KEY = "tn:sidebar-width";
export const SIDEBAR_COLLAPSED_KEY = "tn:sidebar-collapsed";
export const COLLAPSED_FOLDERS_KEY = "tn:collapsed-folders";
export const COLLAPSED_SECTIONS_KEY = "tn:collapsed-sections";
export const INSPECTOR_OPEN_KEY = "tn:inspector-open";
export const SIDEBAR_MIN_WIDTH = 180;
export const SIDEBAR_MAX_WIDTH = 380;
export const SIDEBAR_DEFAULT_WIDTH = 236;
export const SIDEBAR_SECTIONS = ["places", "bookmarks", "smart", "channels"];

export const TEAL = "#41d3da";
export const ACCENT = TEAL;
export const FOLDER_DEFAULT_COLOR = TEAL;
export const CAN_HEVC =
  typeof document !== "undefined" &&
  document.createElement("video").canPlayType('video/mp4; codecs="hvc1"') !== "";

export const CHANNEL_COLORS = ["#7aa2f7", "#e8767e", "#8ec07c", "#e0af68", "#bb9af7", "#41d3da", "#ff9e64", "#73daca"];
// Swatches offered by the right-click "Color" picker (folders + channels).
export const COLOR_SWATCHES = ["#41d3da", "#7aa2f7", "#e8767e", "#8ec07c", "#e0af68", "#bb9af7", "#ff9e64", "#83a598"];

export const FOLDER_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"/></svg>';
export const FOLDER_UPLOAD_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"/><path d="M12 9.2l2.6 2.6h-1.7v3h-1.8v-3H9.4z" fill="#18181a"/></svg>';

export function clampSize(n) { return Math.min(3, Math.max(0, n | 0)); }

export function parseViewSize(raw) {
  return raw !== null && raw !== undefined && raw !== "" && Number.isFinite(Number(raw))
    ? clampSize(Number(raw))
    : 2;
}

export function defaultSortDir(order) {
  return order === "Name" || order === "Type" ? "asc" : "desc";
}

export function normalizeSortOrder(order) {
  return SORT_ORDERS.includes(order) ? order : "Newest";
}

export function normalizeSortDir(dir, order = "Newest") {
  return dir === "asc" || dir === "desc" ? dir : defaultSortDir(order);
}

// Listing filter/facet state — type, size (MiB) and date range, applied
// client-side over the loaded items.
export function defaultFilters() {
  return { kind: "", minMB: null, maxMB: null, tags: [] };
}

export function clampZoom(z) {
  return Number.isFinite(z) ? Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, z)) : 1;
}

export function clampSidebarWidth(w) {
  if (w == null || w === "") return SIDEBAR_DEFAULT_WIDTH;
  const n = Number(w);
  if (!Number.isFinite(n)) return SIDEBAR_DEFAULT_WIDTH;
  return Math.round(Math.min(SIDEBAR_MAX_WIDTH, Math.max(SIDEBAR_MIN_WIDTH, n)));
}

export function readStorage(key) {
  try {
    return typeof localStorage !== "undefined" ? localStorage.getItem(key) : null;
  } catch {
    return null;
  }
}

export function writeStorage(key, value) {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(key, String(value));
  } catch {
    /* ignore */
  }
}

export function removeStorage(key) {
  try {
    if (typeof localStorage !== "undefined") localStorage.removeItem(key);
  } catch {
    /* ignore */
  }
}

export function loadIdSet(key) {
  try {
    const raw = JSON.parse(readStorage(key));
    if (!Array.isArray(raw)) return new Set();
    return new Set(raw.map(Number).filter((n) => Number.isInteger(n) && n > 0));
  } catch {
    return new Set();
  }
}

export function saveIdSet(key, set) {
  writeStorage(key, JSON.stringify([...set]));
}

export function loadStringSet(key, allowed = null) {
  try {
    const raw = JSON.parse(readStorage(key));
    if (!Array.isArray(raw)) return new Set();
    const allow = allowed ? new Set(allowed) : null;
    return new Set(raw.filter((s) => typeof s === "string" && (!allow || allow.has(s))));
  } catch {
    return new Set();
  }
}

export function saveStringSet(key, set) {
  writeStorage(key, JSON.stringify([...set]));
}

export function computeRangeSelection(
  orderedKeys,
  anchorKey,
  targetKey,
  { existing = null, additive = false } = {},
) {
  const out = additive && existing ? new Set(existing) : new Set();
  const targetIdx = orderedKeys.indexOf(targetKey);
  if (targetIdx === -1) return out;
  const anchorIdx = anchorKey != null ? orderedKeys.indexOf(anchorKey) : -1;
  if (anchorIdx === -1) {
    out.add(targetKey);
    return out;
  }
  const lo = Math.min(anchorIdx, targetIdx);
  const hi = Math.max(anchorIdx, targetIdx);
  for (let i = lo; i <= hi; i++) out.add(orderedKeys[i]);
  return out;
}

export function isFolderDescendant(candidateId, ancestorId, folders = state.folders) {
  if (candidateId == null || ancestorId == null) return false;
  if (candidateId === ancestorId) return true;
  const byId = new Map((folders || []).map((f) => [f.id, f]));
  const visited = new Set([candidateId]);
  let cur = byId.get(candidateId);
  while (cur && cur.parent_id != null) {
    if (cur.parent_id === ancestorId) return true;
    if (visited.has(cur.parent_id)) return false;
    visited.add(cur.parent_id);
    cur = byId.get(cur.parent_id);
  }
  return false;
}

// Keep only selected folders whose ancestors are not also selected (prevents
// duplicate deletes or flattening nested subfolders during bulk moves).
export function topLevelSelectedFolders(ids, folders = state.folders) {
  const unique = [];
  const selected = new Set();
  for (const raw of ids || []) {
    const id = Number(raw);
    if (!Number.isInteger(id) || selected.has(id)) continue;
    selected.add(id);
    unique.push(id);
  }
  if (unique.length <= 1) return unique;
  const byId = new Map((folders || []).map((f) => [f.id, f]));
  const out = unique.filter((id) => {
    const visited = new Set([id]);
    let cur = byId.get(id);
    while (cur && cur.parent_id != null && !visited.has(cur.parent_id)) {
      if (selected.has(cur.parent_id)) return false;
      visited.add(cur.parent_id);
      cur = byId.get(cur.parent_id);
    }
    return true;
  });
  return out.length ? out : [Math.min(...unique)];
}

export function hasAnySelection() {
  return (
    state.selection.size > 0 ||
    state.selectedFolders.size > 0 ||
    state.sidebarSelectedFolders.size > 0 ||
    state.selectedLocalFile != null
  );
}

// Right-drag pan offset — persisted so the Home view stays put across restarts.
export function loadGraphPan() {
  try {
    const p = JSON.parse(readStorage(GRAPH_PAN_KEY));
    if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) return { x: p.x, y: p.y };
  } catch {
    /* ignore */
  }
  return { x: 0, y: 0 };
}

const initialViewMode = readStorage(VIEW_KEY);
const initialSort = normalizeSortOrder(readStorage(SORT_KEY));
const initialViewSize = parseViewSize(readStorage(SIZE_KEY));

export const state = {
  view: { kind: "place", id: "home", title: "Home" },
  graph: null,
  history: [],
  forward: [],
  selection: new Set(),
  selectedFolders: new Set(),
  selectionAnchor: null,
  selectedLocalFile: null,
  sidebarSelectedFolders: new Set(),
  sidebarSelectionAnchor: null,
  clipboard: null,
  viewMode: VIEW_MODES.includes(initialViewMode) ? initialViewMode : DEFAULT_VIEW,
  viewSize: initialViewSize,
  graphZoom: clampZoom(Number(readStorage(GRAPH_ZOOM_KEY)) || 1),
  graphPan: loadGraphPan(),
  sidebarWidth: clampSidebarWidth(readStorage(SIDEBAR_WIDTH_KEY)),
  sidebarCollapsed: readStorage(SIDEBAR_COLLAPSED_KEY) === "1",
  inspectorOpen: readStorage(INSPECTOR_OPEN_KEY) === "1",
  collapsedFolders: loadIdSet(COLLAPSED_FOLDERS_KEY),
  collapsedSections: loadStringSet(COLLAPSED_SECTIONS_KEY, SIDEBAR_SECTIONS),
  search: "",
  filters: defaultFilters(),
  sort: initialSort,
  sortDir: normalizeSortDir(readStorage(SORT_DIR_KEY), initialSort),
  detailsHasExtra: false,
  source: "",
  items: [],
  itemsSig: "",
  searchFolders: new Map(),
  pendingReveal: null,
  missingItems: [],
  missingSig: "",
  shownCount: 0,
  shownFolders: 0,
  shownBytes: 0,
  feed: null,
  folders: [],
  foldersSig: "",
  smartViews: [],
  tags: [],
  tagsByItem: new Map(),
  dialogs: [],
  savedMessages: null,
  hiddenChannels: new Set(),
  channelOrder: [],
  channelColors: new Map(),
  showHidden: false,
  locked: false,
  unlocked: false,
  passcodeSet: false,
  lockTimeoutMinutes: 0,
  lastActivity: Date.now(),
  authPersistence: { days: 30, last_login_iso: null },
  storageLimit: null,
  storageUsage: null,
  storageWarned: false,
  afterUnlock: null,
  syncEnabled: false,
  syncStatus: null,
  autoMount: false,
  preferredPlayer: "builtin",
  externalPlayers: { vlc: false, frame: false, mpv: false, iina: false },
};

/* -------- Toast -------- */
export function toast(text, withProgress = false) {
  const t = document.createElement("div");
  t.className = "toast";
  const head = document.createElement("div");
  head.className = "toast-head";
  const span = document.createElement("div");
  span.className = "toast-label";
  span.textContent = text;
  const close = document.createElement("button");
  close.className = "toast-close";
  close.type = "button";
  close.setAttribute("aria-label", "Dismiss");
  close.textContent = "✕";
  close.addEventListener("click", () => t.remove());
  head.append(span, close);
  t.appendChild(head);
  if (withProgress) {
    const p = document.createElement("progress");
    t.appendChild(p);
  }
  $("#toasts").appendChild(t);
  if (!withProgress) setTimeout(() => t.remove(), 2800);
  return t;
}

/* -------- Helpers -------- */
export function humanSize(n) {
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(n < 10 && i > 0 ? 1 : 0)} ${u[i]}`;
}

export function truncate(s, n) { return s.length > n ? `${s.slice(0, n - 1)}…` : s; }

// True when a text field is focused, so global keys (Delete) don't hijack typing.
export function isTypingTarget(el) {
  if (!el) return false;
  const tag = el.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
}
