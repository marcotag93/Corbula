import { state, $, isTypingTarget } from "/scripts/core.js";
import {
  bindHeaderbar, bindAbout, applyViewMode, applyViewSize, closeAllPopovers,
  closeAboutModal, goBack, goForward,
} from "/scripts/navigation.js";
import { bindSidebar } from "/scripts/sidebar.js";
import { bindAuthForms, refreshAuth } from "/scripts/auth.js";
import {
  bindContextMenu, openNewFolderModal, removeSelectedFromFolder,
  copySelection, cutSelection, pasteIntoFolder,
} from "/scripts/contextmenu.js";
import { bindModal, closeModal } from "/scripts/modal.js";
import {
  bindSecurity, bindLockScreen, bindActivityTracking, loadSecurity,
  lockApp, openSecurityModal, closeSecurityModal,
} from "/scripts/security.js";
import { bindViewer, closeViewer } from "/scripts/viewer.js";
import { bindMountSync, initMount } from "/scripts/mount.js";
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
  bindAuthForms();
  bindContextMenu();
  bindKeyboard();
  bindModal();
  bindSecurity();
  bindAbout();
  bindLockScreen();
  bindViewer();
  bindActivityTracking();
  bindMountSync();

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
function bindKeyboard() {
  document.addEventListener("keydown", (ev) => {
    if (state.locked || $("#auth-shell").hidden === false) return;
    if (ev.key === "Escape") { closeAllPopovers(); closeModal(); closeSecurityModal(); closeAboutModal(); closeViewer(); return; }
    if ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && ev.key.toLowerCase() === "z" && !isTypingTarget(ev.target)) {
      ev.preventDefault(); undoLast(); return;
    }
    if ((ev.ctrlKey || ev.metaKey) && (ev.key.toLowerCase() === "y" || (ev.shiftKey && ev.key.toLowerCase() === "z")) && !isTypingTarget(ev.target)) {
      ev.preventDefault(); redoLast(); return;
    }
    if (ev.key === "Delete" && !isTypingTarget(ev.target)) {
      if (state.view && state.view.kind === "folder" && state.selection.size) {
        ev.preventDefault();
        removeSelectedFromFolder();
      }
      return;
    }
    const mod = (ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey;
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
      ev.preventDefault(); applyViewSize(state.viewSize + 1);
      $("#zoom-slider").value = String(state.viewSize);
    }
    if ((ev.ctrlKey || ev.metaKey) && ev.key === "-") {
      ev.preventDefault(); applyViewSize(state.viewSize - 1);
      $("#zoom-slider").value = String(state.viewSize);
    }
  });
}
