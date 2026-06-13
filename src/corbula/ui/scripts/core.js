import { ZOOM_MIN, ZOOM_MAX } from "/scripts/graph.js";

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export const VIEW_MODES = ["grid", "list"];
export const DEFAULT_VIEW = "grid";
export const VIEW_KEY = "tn:view-mode";
export const SIZE_KEY = "tn:view-size";
export const SORT_ORDERS = ["Newest", "Name", "Size"];
export const SORT_KEY = "tn:sort-order";
export const GRAPH_POS_KEY = "tn:graph-pos";
export const GRAPH_ZOOM_KEY = "tn:graph-zoom";
export const GRAPH_PAN_KEY = "tn:graph-pan";

export const TEAL = "#41d3da";
export const CAN_HEVC =
  document.createElement("video").canPlayType('video/mp4; codecs="hvc1"') !== "";

// temporary - this will be refactored ##TODO 
export const CHANNEL_COLORS = ["#7aa2f7", "#f7768e", "#9ece6a", "#e0af68", "#bb9af7", "#41d3da", "#ff9e64", "#73daca"];
// Swatches offered by the right-click "Color" picker (folders + channels).
export const COLOR_SWATCHES = ["#41d3da", "#7aa2f7", "#f7768e", "#9ece6a", "#e0af68", "#bb9af7", "#ff9e64", "#e3b341"];

export const FOLDER_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"/></svg>';
export const FOLDER_UPLOAD_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z"/><path d="M12 9.2l2.6 2.6h-1.7v3h-1.8v-3H9.4z" fill="#0c0d10"/></svg>';

export function clampSize(n) { return Math.min(3, Math.max(0, n | 0)); }

// Listing filter/facet state — type, size (MiB) and date range, applied
// client-side over the loaded items.
export function defaultFilters() {
  return { kind: "", minMB: null, maxMB: null };
}

export function clampZoom(z) {
  return Number.isFinite(z) ? Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, z)) : 1;
}

// Right-drag pan offset — persisted so the Home view stays put across restarts.
export function loadGraphPan() {
  try {
    const p = JSON.parse(localStorage.getItem(GRAPH_PAN_KEY));
    if (p && Number.isFinite(p.x) && Number.isFinite(p.y)) return { x: p.x, y: p.y };
  } catch {
    /* ignore */
  }
  return { x: 0, y: 0 };
}

export const state = {
  view: { kind: "place", id: "home", title: "Home" },
  graph: null,
  history: [],
  forward: [],
  selection: new Set(),
  clipboard: null,
  viewMode: localStorage.getItem(VIEW_KEY) || DEFAULT_VIEW,
  viewSize: clampSize(Number(localStorage.getItem(SIZE_KEY)) || 2),
  graphZoom: clampZoom(Number(localStorage.getItem(GRAPH_ZOOM_KEY)) || 1),
  graphPan: loadGraphPan(),
  search: "",
  filters: defaultFilters(),
  sort: localStorage.getItem(SORT_KEY) || "Newest",
  source: "",
  items: [],
  itemsSig: "",
  shownCount: 0,
  feed: null,
  folders: [],
  foldersSig: "",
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

export function escapeHTML(s) {
  const d = document.createElement("div");
  d.textContent = s;
  return d.innerHTML;
}
