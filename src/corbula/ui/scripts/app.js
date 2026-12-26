import { api } from "/scripts/api.js";
import { state, $, $$, toast, isTypingTarget, hasAnySelection } from "/scripts/core.js";
import {
  bindHeaderbar, bindAbout, applyViewMode, applyViewSize, closeAllPopovers,
  closeAboutModal, goBack, goForward, isHomeView, adjustGraphZoom, navigate,
} from "/scripts/navigation.js";
import { bindSidebar, toggleSidebarCollapsed, clearSidebarSelection } from "/scripts/sidebar.js";
import { selectAllVisible, clearContentSelection } from "/scripts/content.js";
import { bindInspector, toggleInspector } from "/scripts/inspector.js";
import { bindAuthForms, refreshAuth } from "/scripts/auth.js";
import {
  bindContextMenu, openNewFolderModal, removeSelectedFromFolder,
  deleteSelectedFolders, copySelection, cutSelection, pasteIntoFolder,
} from "/scripts/contextmenu.js";
import { bindModal, closeModal } from "/scripts/modal.js";
import {
  bindSecurity, bindLockScreen, bindActivityTracking, loadSecurity,
  lockApp, openSecurityModal, closeSecurityModal,
} from "/scripts/security.js";
import { bindViewer, closeViewer, canQuickLook, openBuiltinViewer, openFile } from "/scripts/viewer.js";
import { bindHealth, closeHealthModal } from "/scripts/health.js";
import { bindMountSync, initMount } from "/scripts/mount.js";
import { bindTransfers } from "/scripts/transfers.js";
import { bindSyncLive } from "/scripts/sync.js";
import { bindUpdates, closeUpdateModal, isUpdateRestarting } from "/scripts/updates.js";
import { undoLast, redoLast } from "/scripts/history.js";

// Called by the desktop launcher when the window is re-shown from the tray.
// Re-applies the passcode lock so a minimized session can't reopen unlocked;
// `openSettings` requests the Security modal once unlocked.
window.corbulaReopen = async (openSettings) => {
  if (state.passcodeSet) {
    state.unlocked = false;
    state.afterUnlock = openSettings ? "security" : null;
    lockApp();
    return;
  }
  await refreshAuth();
  if (openSettings) openSecurityModal();
};

window.addEventListener("DOMContentLoaded", boot);

async function boot() {
  bindHeaderbar();
  bindSidebar();
  bindInspector();
  bindAuthForms();
  bindContextMenu();
  bindKeyboard();
  bindModal();
  bindSecurity();
  bindAbout();
  bindHealth();
  bindLockScreen();
  bindViewer();
  bindFullscreenEscapeGuard();
  bindActivityTracking();
  bindMountSync();
  bindTransfers();
  bindSyncLive();
  bindUpdates();

  // A server-side 423 (e.g. the backend restarted) means re-authentication is
  // required; a passcode must be set for the gate to fire, so show the lock.
  window.addEventListener("corbula:locked", () => {
    state.passcodeSet = true;
    lockApp();
  });

  applyViewMode(state.viewMode);
  applyViewSize(state.viewSize);

  await initMount();
  await loadSecurity();
  // The lock decision lives in refreshAuth so the passcode only ever gates a
  // signed-in session — a logged-out launch goes straight to the login page.
  await refreshAuth();
}

/* -------- Keyboard -------- */
function hasBlockingModal() {
  return (
    !$("#modal-root").hidden ||
    !$("#security-modal").hidden ||
    !$("#about-modal").hidden ||
    !$("#health-modal").hidden ||
    !$("#update-modal").hidden
  );
}

function hasOpenOverlay() {
  return hasBlockingModal() || !$("#viewer").hidden;
}

function hasOpenPopoverOrMenu() {
  return (
    !$("#context-menu").hidden ||
    !$("#context-submenu").hidden ||
    $$(".popover").some((p) => !p.hidden)
  );
}

function isInteractiveSpaceTarget(target) {
  if (!target) return false;
  if (isTypingTarget(target)) return true;
  const tag = target.tagName;
  if (tag === "VIDEO" || tag === "AUDIO" || tag === "BUTTON" || tag === "A") return true;
  return !!target.closest?.(
    "video, audio, button, a, input, select, textarea, [role='menuitem'], [role='tab'], [role='separator'], .sb-list",
  );
}

function activeFullscreenElement() {
  return document.fullscreenElement || document.webkitFullscreenElement || null;
}

function exitDocumentFullscreen() {
  if (!activeFullscreenElement()) return false;
  try {
    const res = document.exitFullscreen?.() ?? document.webkitExitFullscreen?.();
    if (res && typeof res.catch === "function") res.catch(() => {});
    return true;
  } catch {
    return false;
  }
}

let lastFullscreenExitAt = 0;

function bindFullscreenEscapeGuard() {
  const onChange = () => {
    if (!activeFullscreenElement()) lastFullscreenExitAt = Date.now();
  };
  document.addEventListener("fullscreenchange", onChange);
  document.addEventListener("webkitfullscreenchange", onChange);
}

export function handleEscapeKey() {
  if (exitDocumentFullscreen()) return true;
  if (lastFullscreenExitAt && Date.now() - lastFullscreenExitAt < 150) return true;
  if (!$("#viewer").hidden) {
    closeViewer();
    return true;
  }
  if (!$("#modal-root").hidden) {
    closeModal();
    return true;
  }
  if (hasOpenPopoverOrMenu()) {
    closeAllPopovers();
    return true;
  }
  if (
    !$("#security-modal").hidden ||
    !$("#about-modal").hidden ||
    !$("#health-modal").hidden ||
    !$("#update-modal").hidden
  ) {
    if (!$("#update-modal").hidden) {
      if (!isUpdateRestarting()) closeUpdateModal({ cancelActive: true });
      return true;
    }
    if (!$("#security-modal").hidden) closeSecurityModal();
    if (!$("#about-modal").hidden) closeAboutModal();
    if (!$("#health-modal").hidden) closeHealthModal();
    return true;
  }
  if (hasAnySelection()) {
    clearContentSelection();
    clearSidebarSelection();
    state.sidebarSelectionAnchor = null;
    return true;
  }
  return false;
}

export function handleViewEnterKey(ev) {
  if (
    !ev ||
    ev.key !== "Enter" ||
    ev.ctrlKey ||
    ev.metaKey ||
    ev.altKey ||
    ev.shiftKey ||
    ev.repeat ||
    ev.target !== $("#view") ||
    hasOpenOverlay() ||
    hasOpenPopoverOrMenu() ||
    isHomeView()
  ) {
    return false;
  }
  if (state.source === "downloads" && state.selectedLocalFile) {
    ev.preventDefault();
    api.downloads.openLocal(state.selectedLocalFile).catch((e) => toast(`Open failed: ${e.message}`));
    return true;
  }
  if (state.selection.size === 1 && state.selectedFolders.size === 0) {
    const [key] = state.selection;
    const msg = (state.items || []).find((m) => `${m.chat_id}:${m.message_id}` === key);
    if (msg) {
      ev.preventDefault();
      openFile(msg);
      return true;
    }
  }
  if (state.selectedFolders.size === 1 && state.selection.size === 0) {
    const [folderId] = state.selectedFolders;
    const folder = (state.folders || []).find((f) => f.id === folderId);
    if (folder) {
      ev.preventDefault();
      navigate({ kind: "folder", id: folder.id, title: folder.name });
      return true;
    }
  }
  return false;
}

export function handleQuickLookKey(ev) {
  if (
    !ev ||
    (ev.key !== " " && ev.code !== "Space") ||
    ev.ctrlKey ||
    ev.metaKey ||
    ev.altKey ||
    ev.shiftKey ||
    ev.repeat
  ) {
    return false;
  }
  if (hasBlockingModal()) return false;
  if (!$("#viewer").hidden) {
    if (isInteractiveSpaceTarget(ev.target)) return false;
    ev.preventDefault?.();
    closeViewer();
    return true;
  }
  if (hasOpenPopoverOrMenu() || isInteractiveSpaceTarget(ev.target)) return false;
  if (
    isHomeView() ||
    state.source === "downloads" ||
    state.selection.size !== 1 ||
    state.selectedFolders.size !== 0 ||
    state.sidebarSelectedFolders.size !== 0
  ) {
    return false;
  }
  const [key] = state.selection;
  const msg = (state.items || []).find((m) => `${m.chat_id}:${m.message_id}` === key);
  if (!canQuickLook(msg)) return false;
  ev.preventDefault?.();
  openBuiltinViewer(msg);
  return true;
}

function bindKeyboard() {
  document.addEventListener("keydown", (ev) => {
    if (state.locked || $("#auth-shell").hidden === false) return;
    if (ev.key === "Escape") {
      handleEscapeKey();
      return;
    }
    if (handleQuickLookKey(ev)) return;
    if (handleViewEnterKey(ev)) return;
    if (hasOpenOverlay()) return;
    if ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && ev.key.toLowerCase() === "z" && !isTypingTarget(ev.target)) {
      ev.preventDefault(); undoLast(); return;
    }
    if ((ev.ctrlKey || ev.metaKey) && (ev.key.toLowerCase() === "y" || (ev.shiftKey && ev.key.toLowerCase() === "z")) && !isTypingTarget(ev.target)) {
      ev.preventDefault(); redoLast(); return;
    }
    if (ev.key === "Delete" && !isTypingTarget(ev.target)) {
      if (state.sidebarSelectedFolders.size > 0) {
        ev.preventDefault();
        deleteSelectedFolders({ surface: "sidebar" });
        return;
      }
      if (state.selectedFolders.size > 0) {
        ev.preventDefault();
        deleteSelectedFolders({
          surface: "content",
          alsoUnlinkFiles: state.view?.kind === "folder" && state.selection.size > 0,
        });
        return;
      }
      if (state.view && state.view.kind === "folder" && state.selection.size) {
        ev.preventDefault();
        removeSelectedFromFolder();
      }
      return;
    }
    const mod = (ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey;
    if (mod && ev.key.toLowerCase() === "a" && !isTypingTarget(ev.target)) {
      if (!isHomeView() && !(state.view?.kind === "place" && state.view.id === "downloads")) {
        ev.preventDefault();
        selectAllVisible();
      }
      return;
    }
    if (mod && ev.key.toLowerCase() === "b" && !isTypingTarget(ev.target)) {
      ev.preventDefault();
      toggleSidebarCollapsed();
      return;
    }
    if (
      ev.altKey &&
      !ev.ctrlKey &&
      !ev.metaKey &&
      !ev.shiftKey &&
      (ev.key?.toLowerCase() === "i" || ev.code === "KeyI") &&
      !isTypingTarget(ev.target)
    ) {
      if (!isHomeView()) {
        ev.preventDefault();
        toggleInspector();
      }
      return;
    }
    if (mod && (ev.key.toLowerCase() === "f" || ev.key.toLowerCase() === "k")) {
      ev.preventDefault();
      const input = $("#search");
      if (input) {
        input.focus();
        input.select?.();
      }
      return;
    }
    if (mod && ev.key.toLowerCase() === "c" && !isTypingTarget(ev.target)) {
      // Don't hijack a genuine text copy.
      if (state.selection.size && !String(window.getSelection() || "")) {
        ev.preventDefault(); copySelection();
      }
      return;
    }
    if (mod && ev.key.toLowerCase() === "x" && !isTypingTarget(ev.target)) {
      if (state.view && state.view.kind === "folder" && state.selection.size) {
        ev.preventDefault(); cutSelection();
      }
      return;
    }
    if (mod && ev.key.toLowerCase() === "v" && !isTypingTarget(ev.target)) {
      if (state.view && state.view.kind === "folder" && state.clipboard?.items.length) {
        ev.preventDefault(); pasteIntoFolder(state.view.id);
      }
      return;
    }
    if (ev.altKey && ev.key === "ArrowLeft") { ev.preventDefault(); goBack(); }
    if (ev.altKey && ev.key === "ArrowRight") { ev.preventDefault(); goForward(); }
    if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.key.toLowerCase() === "n") {
      ev.preventDefault(); openNewFolderModal();
    }
    if ((ev.ctrlKey || ev.metaKey) && (ev.key === "+" || ev.key === "=")) {
      ev.preventDefault();
      if (isHomeView()) {
        adjustGraphZoom(1.15);
      } else {
        applyViewSize(state.viewSize + 1);
        $("#zoom-slider").value = String(state.viewSize);
      }
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "-") {
      ev.preventDefault();
      if (isHomeView()) {
        adjustGraphZoom(1 / 1.15);
      } else {
        applyViewSize(state.viewSize - 1);
        $("#zoom-slider").value = String(state.viewSize);
      }
    }
  });
}
