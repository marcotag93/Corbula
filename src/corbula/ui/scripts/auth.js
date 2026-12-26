import { api } from "/scripts/api.js";
import { CorbulaGraph } from "/scripts/graph.js";
import { $, state, toast, COLOR_SWATCHES } from "/scripts/core.js";
import {
  lockApp, maybeWarnStorage, updateLockControls, closeSecurityModal,
} from "/scripts/security.js";
import {
  loadFolders, loadDialogs, loadTagsAndSmartViews, resetSidebarAccountState,
} from "/scripts/sidebar.js";
import {
  renderPathbar, closeAllPopovers, closeAboutModal, cancelSearchTimer, resetSearchAndFilters,
} from "/scripts/navigation.js";
import { closeModal } from "/scripts/modal.js";
import { closeHealthModal } from "/scripts/health.js";
import { loadAutoMount, maybeAutoMount, resetAutoMountSession } from "/scripts/mount.js";
import { closeViewer, loadPreferredPlayer } from "/scripts/viewer.js";
import {
  renderView, nextRenderSeq, renderBrokenBanner, resetContentSession, syncDetailsHeader,
  updateToolbar,
} from "/scripts/content.js";
import { clearHistory } from "/scripts/history.js";
import { initSync, resetSyncState } from "/scripts/sync.js";
import { refreshTransfers, resetTransfers } from "/scripts/transfers.js";
import { applyInspectorLayout, clearInspector } from "/scripts/inspector.js";
import { checkForUpdates, resetUpdateUi } from "/scripts/updates.js";

export function showShell(name) {
  $("#auth-shell").hidden = name !== "auth";
  $("#app-shell").hidden = name !== "app";
  $("#lock-shell").hidden = name !== "lock";
  if (name === "auth") startAuthBackdrop();
  else stopAuthBackdrop();
}

/* -------- Login constellation backdrop -------- */
let authBackdrop = null;

// A decorative, non-interactive constellation behind the login card — the same
// engine as the Home graph, fed throwaway data and pinned to ignore the cursor.
function startAuthBackdrop() {
  if (authBackdrop) return;
  const canvas = $("#auth-bg");
  if (!canvas) return;
  authBackdrop = new CorbulaGraph(canvas, { data: decorativeGraphData() });
}

function stopAuthBackdrop() {
  if (authBackdrop) {
    authBackdrop.destroy();
    authBackdrop = null;
  }
}

function decorativeGraphData() {
  const nodes = [];
  const links = [];
  const count = 14;
  for (let i = 0; i < count; i++) {
    nodes.push({
      id: `d${i}`,
      label: "",
      type: "channel",
      color: COLOR_SWATCHES[i % COLOR_SWATCHES.length],
      bytes: 1 + Math.floor(Math.random() * 80) ** 2,
    });
    if (i > 0 && Math.random() < 0.7) {
      links.push({ source: `d${Math.floor(Math.random() * i)}`, target: `d${i}`, kind: "nest" });
    }
  }
  return { nodes, links };
}

/* -------- Auth -------- */
export async function refreshAuth({ deferAutoMount = false } = {}) {
  let st;
  try {
    st = await api.auth.status();
  } catch {
    st = { state: "logged_out" };
  }
  // The passcode guards only a signed-in session. If we are not signed in, wipe
  // any leftover passcode (e.g. one that survived a logout under an older build,
  // or a session that expired) so it can't lock a subsequent login.
  if (st.state !== "logged_in" && state.passcodeSet) {
    try {
      await api.security.reset();
    } catch {
      /* ignore — best-effort cleanup */
    }
    state.passcodeSet = false;
    state.locked = false;
    state.unlocked = false;
    state.lockTimeoutMinutes = 0;
    updateLockControls();
  }
  switch (st.state) {
    case "logged_in":
      // Gate a signed-in session behind the passcode until it is unlocked.
      if (state.passcodeSet && !state.unlocked) {
        lockApp();
        return false;
      }
      showShell("app");
      renderPathbar();
      updateToolbar();
      applyInspectorLayout();
      const results = await Promise.allSettled([
        loadFolders(undefined, { refreshHome: false }),
        loadDialogs(true),
        loadPreferredPlayer(),
        loadAutoMount(),
        loadTagsAndSmartViews(),
      ]);
      if (state.locked) return false;
      const failed = results.find((r) => r.status === "rejected");
      if (failed) {
        const msg = failed.reason?.message || String(failed.reason || "Connection error");
        toast(`Unable to refresh Telegram data: ${msg}`);
      }
      renderPathbar();
      renderView();
      maybeWarnStorage();
      void refreshTransfers({ silent: true });
      void initSync(); // pull, flush pending ops, and check segment warning if needed
      void checkForUpdates({ manual: false, force: false });
      if (!deferAutoMount) void maybeAutoMount({ reason: "startup" });
      return true;
    case "awaiting_code":
      showAuthStep("code");
      return false;
    case "awaiting_password":
      showAuthStep("password");
      return false;
    default:
      showShell("auth");
      showAuthStep("credentials");
      return false;
  }
}

function showAuthStep(step) {
  showShell("auth");
  $("#auth-credentials").hidden = step !== "credentials";
  $("#auth-phone").hidden = step !== "phone";
  $("#auth-code").hidden = step !== "code";
  $("#auth-password").hidden = step !== "password";
  $("#auth-error").hidden = true;
}

export function bindAuthForms() {
  bindAuthForm("#auth-credentials", async (fd) => {
    await api.auth.setCredentials(Number(fd.get("api_id")), fd.get("api_hash"));
    showAuthStep("phone");
  });
  bindAuthForm("#auth-phone", async (fd) => {
    await api.auth.start(fd.get("phone"));
    showAuthStep("code");
  });
  bindAuthForm("#auth-code", async (fd) => {
    const res = await api.auth.code(fd.get("code"));
    if (res.state === "awaiting_password") showAuthStep("password");
    else await refreshAuth();
  });
  bindAuthForm("#auth-password", async (fd, form) => {
    await api.auth.password(fd.get("password"));
    form.reset();
    await refreshAuth();
  });
}

function bindAuthForm(selector, handler) {
  const form = $(selector);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    if (form.dataset.busy === "1") return;
    form.dataset.busy = "1";
    if (btn) btn.disabled = true;
    $("#auth-error").hidden = true;
    try {
      await handler(new FormData(form), form);
    } catch (e) {
      const el = $("#auth-error");
      el.textContent = e.message || String(e);
      el.hidden = false;
    } finally {
      form.dataset.busy = "0";
      if (btn) btn.disabled = false;
    }
  });
}

export async function onLogout() {
  resetSyncState();
  resetTransfers();
  resetSidebarAccountState();
  cancelSearchTimer();
  resetContentSession();
  nextRenderSeq();
  closeViewer();
  closeAllPopovers();
  closeModal();
  closeSecurityModal();
  closeAboutModal();
  closeHealthModal();
  resetUpdateUi({ clearStatus: true });
  clearInspector();
  resetAutoMountSession();
  await api.auth.logout();
  if (state.graph) {
    state.graph.destroy();
    state.graph = null;
  }
  // Logout clears the local passcode and caches server-side; mirror that in
  // memory so no previous account state survives across sign-out.
  state.view = { kind: "place", id: "home", title: "Home" };
  state.history = [];
  state.forward = [];
  state.selection.clear();
  state.selectedFolders.clear();
  state.selectionAnchor = null;
  state.selectedLocalFile = null;
  state.sidebarSelectedFolders.clear();
  state.sidebarSelectionAnchor = null;
  state.clipboard = null;
  state.detailsHasExtra = false;
  state.smartViews = [];
  state.tags = [];
  state.tagsByItem = new Map();
  resetSearchAndFilters();
  state.source = "";
  state.items = [];
  state.itemsSig = "";
  state.searchFolders = new Map();
  state.pendingReveal = null;
  state.missingItems = [];
  state.missingSig = "";
  state.shownCount = 0;
  state.shownFolders = 0;
  state.shownBytes = 0;
  state.feed = null;
  state.folders = [];
  state.foldersSig = "";
  state.dialogs = [];
  state.savedMessages = null;
  state.hiddenChannels = new Set();
  state.channelOrder = [];
  state.channelColors = new Map();
  state.showHidden = false;
  state.passcodeSet = false;
  state.locked = false;
  state.unlocked = false;
  state.lockTimeoutMinutes = 0;
  state.storageLimit = null;
  state.storageUsage = null;
  state.storageWarned = false;
  state.afterUnlock = null;
  state.remountOnUnlock = false;
  state.syncEnabled = false;
  state.syncStatus = null;
  state.autoMount = false;
  state.preferredPlayer = "builtin";
  state.externalPlayers = { vlc: false, frame: false, mpv: false, iina: false };
  if (state.mount) {
    state.mount = { ...state.mount, mounted: false, mountpoint: null };
  }
  $("#folders")?.replaceChildren();
  $("#smart-views")?.replaceChildren();
  const sbTags = $("#sidebar-tags");
  if (sbTags) {
    sbTags.hidden = true;
    sbTags.replaceChildren();
  }
  const svEmpty = $("#smart-views-empty");
  if (svEmpty) svEmpty.hidden = true;
  $("#dialogs")?.replaceChildren();
  $("#view")?.replaceChildren();
  syncDetailsHeader({ visible: false });
  renderBrokenBanner();
  clearHistory();
  updateLockControls();
  await refreshAuth();
}
