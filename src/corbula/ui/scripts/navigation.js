import { api } from "/scripts/api.js";
import { ZOOM_MIN, ZOOM_MAX } from "/scripts/graph.js";
import {
  $, $$, state, toast, VIEW_MODES, DEFAULT_VIEW, VIEW_KEY, SIZE_KEY,
  SORT_ORDERS, SORT_KEY, GRAPH_ZOOM_KEY, GRAPH_PAN_KEY, clampSize, clampZoom,
  defaultFilters,
} from "/scripts/core.js";
import { highlightSidebar } from "/scripts/sidebar.js";
import {
  renderView, startChatFeed, paintItems, onViewScroll, runLibrarySearch, isSearchView,
  markFilterChip,
} from "/scripts/content.js";
import {
  hideContextMenu, openNewFolderModal, uploadToFolderPrompt,
  exportAllFolders, importFolders,
} from "/scripts/contextmenu.js";
import { onLogout } from "/scripts/auth.js";
import { openDownloadsPathDialog } from "/scripts/modal.js";
import { openSecurityModal, lockApp } from "/scripts/security.js";
import { initMount, mountDrive, unmountDrive } from "/scripts/mount.js";

/* -------- Navigation -------- */
export function navigate(view, push = true) {
  if (push) {
    state.history.push(state.view);
    state.forward = [];
  }
  state.view = view;
  enterLocation();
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

function enterLocation() {
  state.selection.clear();
  clearSearch();
  clearFilters();
  highlightSidebar();
  renderPathbar();
  renderView();
}

function clearSearch() {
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
  $$("#filter-pop [data-facet-kind]").forEach((b) =>
    b.classList.toggle("active", b.dataset.facetKind === f.kind),
  );
  const set = (sel, val) => {
    const el = $(sel);
    if (el) el.value = val == null ? "" : String(val);
  };
  set("#filter-min", f.minMB);
  set("#filter-max", f.maxMB);
  markFilterChip();
}

export function renderPathbar() {
  const pb = $("#pathbar");
  pb.replaceChildren();
  const root = makePathBtn("Telegram", () => {
    navigate({ kind: "place", id: "home", title: "Home" });
  });
  pb.appendChild(root);
  if (state.view) {
    pb.appendChild(makePathSep());
    pb.appendChild(makePathBtn(state.view.title || "(none)", null, true));
  }
}

function makePathBtn(label, onClick, current = false) {
  const btn = document.createElement("button");
  btn.className = "path-btn" + (current ? " current" : "");
  btn.type = "button";
  btn.textContent = label;
  if (onClick) btn.addEventListener("click", onClick);
  return btn;
}

function makePathSep() {
  const s = document.createElement("span");
  s.className = "path-sep";
  s.textContent = "›";
  return s;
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

  let searchTimer = null;
  $("#search").addEventListener("input", (ev) => {
    state.search = ev.target.value;
    if (state.view && state.view.kind === "chat") {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => startChatFeed(state.search.trim()), 250);
    } else if (isSearchView()) {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => runLibrarySearch(), 250);
    } else {
      paintItems();
    }
  });

  $("#view").addEventListener("scroll", onViewScroll, { passive: true });

  $("#sort-chip").addEventListener("click", () => {
    const next = (SORT_ORDERS.indexOf(state.sort) + 1) % SORT_ORDERS.length;
    state.sort = SORT_ORDERS[next];
    localStorage.setItem(SORT_KEY, state.sort);
    $("#sort-label").textContent = state.sort;
    paintItems();
  });

  bindFilterControls();

  $("#upload-here").addEventListener("click", uploadToCurrentFolder);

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
      paintItems();
    });
  });

  const bindNum = (sel, key) => {
    $(sel).addEventListener("input", (ev) => {
      const raw = ev.target.value;
      state.filters[key] = raw === "" ? null : Math.max(0, Number(raw));
      markFilterChip();
      paintItems();
    });
  };
  bindNum("#filter-min", "minMB");
  bindNum("#filter-max", "maxMB");

  $("#filter-clear").addEventListener("click", () => {
    state.filters = defaultFilters();
    syncFilterControls();
    paintItems();
  });
}

export function applyViewMode(mode) {
  if (!VIEW_MODES.includes(mode)) mode = DEFAULT_VIEW;
  state.viewMode = mode;
  localStorage.setItem(VIEW_KEY, mode);
  const v = $("#view");
  v.classList.remove("view-grid", "view-list");
  v.classList.add(`view-${mode}`);
  $$(".hb-view [data-view-mode]").forEach((b) => {
    b.classList.toggle("active", b.dataset.viewMode === mode);
  });
}

export function applyViewSize(size) {
  state.viewSize = clampSize(size);
  localStorage.setItem(SIZE_KEY, String(state.viewSize));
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
    slider.setAttribute("aria-label", "Icon size");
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
  $$(".hb-menu [aria-expanded]").forEach((b) => b.setAttribute("aria-expanded", "false"));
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

async function showAbout() {
  let info;
  try {
    info = await api.meta();
  } catch {
    info = { name: "Corbula", version: "" };
  }
  $("#about-version").textContent = info.version ? `version ${info.version}` : "";
  $("#about-modal").hidden = false;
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
