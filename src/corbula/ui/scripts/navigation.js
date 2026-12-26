import { api } from "/scripts/api.js";
import { ZOOM_MIN, ZOOM_MAX } from "/scripts/graph.js";
import {
  $, $$, state, toast, VIEW_MODES, DEFAULT_VIEW, VIEW_KEY, SIZE_KEY,
  SORT_ORDERS, SORT_KEY, SORT_DIR_KEY, GRAPH_ZOOM_KEY, GRAPH_PAN_KEY,
  clampSize, clampZoom, defaultFilters, defaultSortDir, writeStorage,
} from "/scripts/core.js";
import { highlightSidebar, clearSidebarSelection } from "/scripts/sidebar.js";
import {
  renderView, startChatFeed, paintItems, onViewScroll, runLibrarySearch, isSearchView,
  markFilterChip, refreshCurrentFolder, toggleBrokenDetails, cleanupBrokenItems, filtersActive,
  formatSortLabel, syncDetailsHeader, clearContentSelection,
} from "/scripts/content.js";
import {
  hideContextMenu, openNewFolderModal, uploadToFolderPrompt,
  exportAllFolders, importFolders, openSaveSmartViewModal,
} from "/scripts/contextmenu.js";
import { onLogout } from "/scripts/auth.js";
import { openDownloadsPathDialog } from "/scripts/modal.js";
import { openSecurityModal, lockApp } from "/scripts/security.js";
import { openHealthModal } from "/scripts/health.js";
import { initMount, mountDrive, unmountDrive } from "/scripts/mount.js";
import { applyInspectorLayout } from "/scripts/inspector.js";
import { syncAboutUpdateStatus } from "/scripts/updates.js";

/* -------- Navigation -------- */
let searchTimer = null;

export function cancelSearchTimer() {
  if (searchTimer) {
    clearTimeout(searchTimer);
    searchTimer = null;
  }
}

export function navigate(view, push = true, opts = {}) {
  if (push) {
    state.history.push(state.view);
    state.forward = [];
  }
  state.view = view;
  enterLocation(opts);
}

export function goBack() {
  if (!state.history.length) return;
  state.forward.push(state.view);
  state.view = state.history.pop();
  enterLocation();
}

export function goForward() {
  if (!state.forward.length) return;
  state.history.push(state.view);
  state.view = state.forward.pop();
  enterLocation();
}

function enterLocation({ preserveSearch = false, deferSearch = false } = {}) {
  closeAllPopovers();
  state.selection.clear();
  state.selectedFolders.clear();
  state.selectionAnchor = null;
  state.selectedLocalFile = null;
  clearSidebarSelection({ notify: false });
  state.sidebarSelectionAnchor = state.view?.kind === "folder" ? state.view.id : null;
  if (!preserveSearch) {
    clearSearch();
    clearFilters();
  }
  highlightSidebar({ expandAncestors: true });
  renderPathbar();
  applyInspectorLayout();
  renderView({ deferSearch });
}

export function resetSearchAndFilters() {
  clearSearch();
  clearFilters();
}

function clearSearch() {
  cancelSearchTimer();
  state.search = "";
  const input = $("#search");
  if (input) input.value = "";
}

function clearFilters() {
  state.filters = defaultFilters();
  syncFilterControls();
}

// Reflect state.filters into the popover controls + chip.
function syncFilterControls() {
  const f = state.filters;
  $$("#filter-pop [data-facet-kind]").forEach((b) => {
    const active = b.dataset.facetKind === f.kind;
    b.classList.toggle("active", active);
    b.setAttribute("aria-pressed", String(active));
  });
  const set = (sel, val) => {
    const el = $(sel);
    if (el) el.value = val == null ? "" : String(val);
  };
  set("#filter-min", f.minMB);
  set("#filter-max", f.maxMB);
  renderFilterTagChips();
  markFilterChip();
  updateSaveSmartButton();
}

export function canSaveSmartView() {
  const view = state.view;
  if (!view || (view.kind === "place" && (view.id === "home" || view.id === "downloads"))) {
    return false;
  }
  if (view.kind === "smart") return false;
  return !!(view.kind === "tag" || state.search.trim() || filtersActive());
}

export function updateSaveSmartButton() {
  const show = canSaveSmartView();
  const popBtn = $("#filter-save-smart");
  if (popBtn) popBtn.hidden = !show;
  const barBtn = $("#save-smart-view");
  if (barBtn) barBtn.hidden = !show;
}

export function renderFilterTagChips() {
  const available = state.tags || [];
  const valid = new Set(available.map((e) => e.tag));
  if (Array.isArray(state.filters.tags) && state.filters.tags.some((t) => !valid.has(t))) {
    state.filters.tags = state.filters.tags.filter((t) => valid.has(t));
    markFilterChip();
    updateSaveSmartButton();
  }
  const wrap = $("#filter-tags-wrap");
  const list = $("#filter-tags");
  if (!wrap || !list) return;
  if (!available.length) {
    wrap.hidden = true;
    list.replaceChildren();
    return;
  }
  wrap.hidden = false;
  const active = new Set(state.filters.tags || []);
  const nodes = available.map((entry) => {
    const isActive = active.has(entry.tag);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "filter-tag" + (isActive ? " active" : "");
    btn.setAttribute("aria-pressed", String(isActive));
    btn.textContent = `#${entry.tag}`;
    btn.addEventListener("click", () => {
      const next = new Set(state.filters.tags || []);
      if (next.has(entry.tag)) next.delete(entry.tag);
      else next.add(entry.tag);
      state.filters.tags = [...next];
      syncFilterControls();
      if (isSearchView()) {
        cancelSearchTimer();
        runLibrarySearch();
      } else {
        paintItems();
      }
    });
    return btn;
  });
  list.replaceChildren(...nodes);
}

export function buildBreadcrumbTrail(view, folders = state.folders) {
  const trail = [
    { label: "Telegram", view: { kind: "place", id: "home", title: "Home" }, current: false },
  ];
  if (!view) return trail;
  if (view.kind === "folder") {
    const byId = new Map((folders || []).map((f) => [f.id, f]));
    const chain = [];
    const visited = new Set();
    let cur = byId.get(view.id);
    while (cur && !visited.has(cur.id)) {
      visited.add(cur.id);
      chain.push(cur);
      cur = cur.parent_id != null ? byId.get(cur.parent_id) : null;
    }
    chain.reverse();
    if (chain.length) {
      chain.forEach((f, idx) => {
        const isLast = idx === chain.length - 1;
        trail.push({
          label: f.name,
          view: isLast ? null : { kind: "folder", id: f.id, title: f.name },
          current: isLast,
        });
      });
      return trail;
    }
  } else if (view.kind === "smart") {
    trail.push({
      label: "Smart Views",
      view: { kind: "place", id: "search", title: "Search" },
      current: false,
    });
    trail.push({ label: view.title || "(smart view)", view: null, current: true });
    return trail;
  } else if (view.kind === "tag") {
    trail.push({
      label: "Tags",
      view: { kind: "place", id: "search", title: "Search" },
      current: false,
    });
    trail.push({ label: view.title || `#${view.id}`, view: null, current: true });
    return trail;
  }
  trail.push({ label: view.title || "(none)", view: null, current: true });
  return trail;
}

export function renderPathbar() {
  const pb = $("#pathbar");
  pb.replaceChildren();
  const trail = buildBreadcrumbTrail(state.view, state.folders);
  trail.forEach((crumb, idx) => {
    if (idx > 0) pb.appendChild(makePathSep());
    pb.appendChild(
      makePathBtn(
        crumb.label,
        crumb.view ? () => navigate(crumb.view) : null,
        crumb.current,
      ),
    );
  });
}

function makePathBtn(label, onClick, current = false) {
  const btn = document.createElement("button");
  btn.className = "path-btn" + (current ? " current" : "");
  btn.type = "button";
  btn.textContent = label;
  btn.title = label;
  if (current) btn.setAttribute("aria-current", "page");
  if (onClick) btn.addEventListener("click", onClick);
  return btn;
}

function makePathSep() {
  const s = document.createElement("span");
  s.className = "path-sep";
  s.setAttribute("aria-hidden", "true");
  s.textContent = "/";
  return s;
}

export function handleSearchInput(value, { immediate = false } = {}) {
  if (state.locked) return;
  state.search = value;
  updateSaveSmartButton();
  cancelSearchTimer();
  const view = state.view;
  if (view && view.kind === "chat") {
    const run = () => {
      searchTimer = null;
      if (state.view && state.view.kind === "chat") startChatFeed(state.search.trim());
    };
    if (immediate) run();
    else searchTimer = setTimeout(run, 250);
    return;
  }
  if (view && view.kind === "place" && view.id === "downloads") {
    paintItems();
    return;
  }
  const runGlobal = () => {
    searchTimer = null;
    if (isSearchView()) runLibrarySearch();
  };
  if (!isSearchView()) {
    if (!state.search.trim()) return;
    navigate(
      { kind: "place", id: "search", title: "Search" },
      true,
      { preserveSearch: true, deferSearch: true },
    );
  }
  if (immediate) runGlobal();
  else searchTimer = setTimeout(runGlobal, 90);
}

/* -------- View modes -------- */
export function bindHeaderbar() {
  $("#back").addEventListener("click", goBack);
  $("#forward").addEventListener("click", goForward);

  $$(".hb-view [data-view-mode]").forEach((btn) => {
    btn.addEventListener("click", () => applyViewMode(btn.dataset.viewMode));
  });

  const slider = $("#zoom-slider");
  slider.value = String(state.viewSize);
  // The status-bar slider doubles as the Home-graph zoom; on Home it drives the
  // graph (continuous), elsewhere it scales the grid/list icons (stepped).
  slider.addEventListener("input", () => {
    if (isHomeView()) setGraphZoom(Number(slider.value));
    else applyViewSize(Number(slider.value));
  });

  const searchInput = $("#search");
  searchInput.addEventListener("input", (ev) => handleSearchInput(ev.target.value));
  searchInput.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      handleSearchInput(ev.target.value, { immediate: true });
    }
  });

  const viewEl = $("#view");
  viewEl.addEventListener("scroll", onViewScroll, { passive: true });
  viewEl.addEventListener("click", (ev) => {
    if (ev.target === viewEl) clearContentSelection();
  });

  $("#sort-chip").addEventListener("click", () => {
    const next = (SORT_ORDERS.indexOf(state.sort) + 1) % SORT_ORDERS.length;
    state.sort = SORT_ORDERS[next];
    state.sortDir = defaultSortDir(state.sort);
    writeStorage(SORT_KEY, state.sort);
    writeStorage(SORT_DIR_KEY, state.sortDir);
    $("#sort-label").textContent = formatSortLabel();
    paintItems();
  });

  bindFilterControls();

  $("#refresh-folder").addEventListener("click", refreshCurrentFolder);
  $("#save-smart-view")?.addEventListener("click", () => openSaveSmartViewModal());
  $("#upload-here").addEventListener("click", uploadToCurrentFolder);
  $("#broken-details-toggle").addEventListener("click", toggleBrokenDetails);
  $("#broken-cleanup").addEventListener("click", () => cleanupBrokenItems());

  $$(".menubar .hb-menu").forEach((menu) => {
    const btn = $(".menu-btn", menu);
    const pop = $(".popover", menu);
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      togglePopover(pop, btn);
      // Re-sync the Mount/Unmount items with the live mount state on open.
      if (!pop.hidden && btn.dataset.menu === "settings") initMount();
    });
    pop.addEventListener("click", (ev) => {
      const item = ev.target.closest(".pop-item");
      if (!item) return;
      closeAllPopovers();
      runMenuAction(item.dataset.action);
    });
  });

  $("#quick-lock").addEventListener("click", (ev) => {
    ev.stopPropagation();
    closeAllPopovers();
    lockApp();
  });

  document.addEventListener("click", closeAllPopovers);
}

function bindFilterControls() {
  const chip = $("#filter-chip");
  const pop = $("#filter-pop");
  chip.addEventListener("click", (ev) => {
    ev.stopPropagation();
    togglePopover(pop, chip);
  });
  // Keep clicks inside the panel from bubbling to the document close handler.
  pop.addEventListener("click", (ev) => ev.stopPropagation());

  $$("[data-facet-kind]", pop).forEach((btn) => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.facetKind;
      state.filters.kind = state.filters.kind === k ? "" : k;
      syncFilterControls();
      if (isSearchView()) {
        cancelSearchTimer();
        runLibrarySearch();
      } else {
        paintItems();
      }
    });
  });

  const bindNum = (sel, key) => {
    $(sel).addEventListener("input", (ev) => {
      const raw = ev.target.value;
      const parsed = raw === "" ? null : Number(raw);
      state.filters[key] = parsed != null && Number.isFinite(parsed) ? Math.max(0, parsed) : null;
      markFilterChip();
      updateSaveSmartButton();
      if (isSearchView()) {
        cancelSearchTimer();
        searchTimer = setTimeout(() => {
          searchTimer = null;
          if (isSearchView()) runLibrarySearch();
        }, 90);
      } else {
        paintItems();
      }
    });
  };
  bindNum("#filter-min", "minMB");
  bindNum("#filter-max", "maxMB");

  $("#filter-save-smart")?.addEventListener("click", () => {
    closeAllPopovers();
    openSaveSmartViewModal();
  });

  $("#filter-clear").addEventListener("click", () => {
    state.filters = defaultFilters();
    syncFilterControls();
    if (isSearchView()) {
      cancelSearchTimer();
      runLibrarySearch();
    } else {
      paintItems();
    }
  });
}

export function applyViewMode(mode) {
  if (!VIEW_MODES.includes(mode)) mode = DEFAULT_VIEW;
  state.viewMode = mode;
  writeStorage(VIEW_KEY, mode);
  const v = $("#view");
  v.classList.remove("view-details", "view-grid", "view-list");
  v.classList.add(`view-${mode}`);
  $$(".hb-view [data-view-mode]").forEach((b) => {
    const active = b.dataset.viewMode === mode;
    b.classList.toggle("active", active);
    b.setAttribute("aria-pressed", String(active));
  });
  syncDetailsHeader();
  configureZoomSlider();
}

export function applyViewSize(size) {
  state.viewSize = clampSize(size);
  writeStorage(SIZE_KEY, state.viewSize);
  const v = $("#view");
  for (let i = 0; i <= 3; i++) v.classList.remove(`view-size-${i}`);
  v.classList.add(`view-size-${state.viewSize}`);
}

export function isHomeView() {
  return !!state.view && state.view.kind === "place" && state.view.id === "home";
}

// Slider → graph zoom. The graph (if open) applies it; persisted for restarts.
function setGraphZoom(z) {
  state.graphZoom = clampZoom(z);
  if (state.graph) state.graph.setZoom(state.graphZoom);
  saveGraphZoom(state.graphZoom);
}

export function adjustGraphZoom(factor) {
  setGraphZoom(state.graphZoom * factor);
  const slider = $("#zoom-slider");
  if (slider) slider.value = String(state.graphZoom);
}

// Mouse-wheel → graph reports its new zoom; mirror it onto the slider.
export function onGraphZoom(z) {
  state.graphZoom = clampZoom(z);
  $("#zoom-slider").value = String(state.graphZoom);
  saveGraphZoom(state.graphZoom);
}

function saveGraphZoom(z) {
  localStorage.setItem(GRAPH_ZOOM_KEY, String(z));
}

export function onGraphPan(x, y) {
  state.graphPan = { x, y };
  localStorage.setItem(GRAPH_PAN_KEY, JSON.stringify(state.graphPan));
}

// Reconfigure the shared status-bar slider for the active view: a continuous
// zoom range on Home, the stepped icon-size range everywhere else.
export function configureZoomSlider() {
  const slider = $("#zoom-slider");
  if (!slider) return;
  if (isHomeView()) {
    slider.min = String(ZOOM_MIN);
    slider.max = String(ZOOM_MAX);
    slider.step = "any";
    slider.value = String(state.graphZoom);
    slider.setAttribute("aria-label", "Zoom");
  } else {
    slider.min = "0";
    slider.max = "3";
    slider.step = "1";
    slider.value = String(state.viewSize);
    slider.setAttribute("aria-label", state.viewMode === "grid" ? "Icon size" : "Row density");
  }
}

/* -------- Popovers -------- */
function togglePopover(selectorOrEl, anchor) {
  const pop = typeof selectorOrEl === "string" ? $(selectorOrEl) : selectorOrEl;
  const open = !pop.hidden;
  closeAllPopovers();
  if (!open) {
    pop.hidden = false;
    if (anchor) anchor.setAttribute("aria-expanded", "true");
  }
}

export function closeAllPopovers() {
  $$(".popover").forEach((p) => (p.hidden = true));
  $$(".hb-menu [aria-expanded], #transfers-btn, #filter-chip").forEach((b) =>
    b.setAttribute("aria-expanded", "false"),
  );
  hideContextMenu();
}

async function runMenuAction(action) {
  switch (action) {
    case "new-folder": return openNewFolderModal();
    case "export-folders": return exportAllFolders();
    case "import-folders": return importFolders();
    case "logout": return onLogout();
    case "set-downloads-path": return openDownloadsPathDialog();
    case "security": return openSecurityModal();
    case "system-health": return openHealthModal();
    case "mount-drive": return mountDrive();
    case "unmount-drive": return unmountDrive();
    case "lock-now": return lockApp();
    case "upload-file": return uploadToCurrentFolder();
    case "about": return showAbout();
    case "quit": return window.pywebview?.api?.quit();
  }
}

function uploadToCurrentFolder() {
  if (state.view.kind !== "folder") {
    toast("Open a bookmark folder first");
    return;
  }
  const folder = state.folders.find((f) => f.id === state.view.id);
  if (!folder) {
    toast("Open a bookmark folder first");
    return;
  }
  uploadToFolderPrompt(folder);
}

export async function showAbout() {
  if (state.locked) return;
  let info;
  try {
    info = await api.meta();
  } catch {
    info = { name: "Corbula", version: "" };
  }
  if (state.locked) return;
  $("#about-version").textContent = info.version ? `version ${info.version}` : "";
  syncAboutUpdateStatus();
  $("#about-modal").hidden = false;
  setTimeout(() => {
    if (!state.locked && !$("#about-modal").hidden) {
      $("#about-modal button[data-about-dismiss]")?.focus?.();
    }
  }, 0);
}

export function closeAboutModal() {
  $("#about-modal").hidden = true;
}

export function bindAbout() {
  $("#about-modal").addEventListener("click", (ev) => {
    if (ev.target.matches("[data-about-dismiss]")) {
      closeAboutModal();
      return;
    }
    if (ev.target.closest("#about-health-btn")) {
      closeAboutModal();
      void openHealthModal();
      return;
    }
    const copyBtn = ev.target.closest(".copy-email");
    if (copyBtn) copyEmail(copyBtn);
  });
}

async function copyEmail(btn) {
  const text = btn.dataset.copy;
  if (!text) return;
  const ok = await copyToClipboard(text);
  toast(ok ? `Copied ${text}` : "Copy failed");
  if (ok) {
    btn.classList.add("copied");
    setTimeout(() => btn.classList.remove("copied"), 1200);
  }
}

async function copyToClipboard(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall back to execCommand below */
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.cssText = "position:fixed;left:-9999px;opacity:0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}
