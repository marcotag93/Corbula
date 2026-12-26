import { api } from "/scripts/api.js";
import { $, $$, state, toast, humanSize } from "/scripts/core.js";
import { closeAllPopovers, closeAboutModal, cancelSearchTimer } from "/scripts/navigation.js";
import { nextRenderSeq } from "/scripts/content.js";
import { closeModal } from "/scripts/modal.js";
import {
  closeViewer, loadPreferredPlayer, buildPlayerSelectOptions,
  EXTERNAL_PLAYER_ORDER, PLAYER_LABELS,
} from "/scripts/viewer.js";
import { showShell, refreshAuth } from "/scripts/auth.js";
import { closeHealthModal, openHealthModal } from "/scripts/health.js";
import {
  initMount, isAutoMountInFlight, loadAutoMount, maybeAutoMount, resetAutoMountSession,
} from "/scripts/mount.js";
import {
  clearPrunePanel,
  loadSyncStatus,
  renderSyncModal,
  bindSyncModal,
  saveSyncSettings,
  stopSyncLive,
} from "/scripts/sync.js";
import { stopTransferPolling } from "/scripts/transfers.js";
import { clearInspector, renderInspector } from "/scripts/inspector.js";
import { resetUpdateUi } from "/scripts/updates.js";

/* -------- Security & app lock -------- */
export const PREF_TABS = ["security", "playback", "sync", "storage"];

let pendingLockUnmount = Promise.resolve();
let autoLockChecking = false;
let activePrefsTab = "security";
let secOpenSeq = 0;

export function getActivePreferencesTab() {
  return activePrefsTab;
}

export function selectPreferencesTab(tabName = "security") {
  const next = PREF_TABS.includes(tabName) ? tabName : "security";
  activePrefsTab = next;
  for (const btn of $$("#security-modal [data-pref-tab]")) {
    const active = btn.dataset.prefTab === next;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
    btn.setAttribute("tabindex", active ? "0" : "-1");
  }
  for (const panel of $$("#security-modal [data-pref-panel]")) {
    panel.hidden = panel.dataset.prefPanel !== next;
  }
  const content = $("#security-modal .prefs-content");
  if (content && "scrollTop" in content) content.scrollTop = 0;
  return next;
}

function focusPreferencesTab(tabName = activePrefsTab) {
  let selector = "#sec-new";
  if (tabName === "playback") {
    selector = "#sec-preferred-player";
  } else if (tabName === "sync") {
    selector =
      state.syncStatus?.encrypted && !state.syncStatus?.has_passphrase
        ? "#sec-sync-passphrase"
        : "#sec-sync-enabled";
  } else if (tabName === "storage") {
    selector = "#sec-storage-limit";
  }
  const el = $(selector);
  if (el && !el.hidden && !el.disabled) el.focus?.();
}

export async function loadSecurity() {
  try {
    const st = await api.security.status();
    state.passcodeSet = st.passcode_set;
    state.lockTimeoutMinutes = st.lock_timeout_minutes;
  } catch {
    state.passcodeSet = false;
  }
  updateLockControls();
  markActivity();
}

// Show the Lock Now menu item and the quick-lock menubar button only when a
// passcode is set; both are hidden otherwise.
export function updateLockControls() {
  const show = !!state.passcodeSet;
  const lockNow = $("[data-action='lock-now']");
  if (lockNow) lockNow.hidden = !show;
  const quickLock = $("#quick-lock");
  if (quickLock) quickLock.hidden = !show;
}

export function bindLockScreen() {
  $("#lock-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const form = ev.target;
    const btn = form.querySelector('button[type="submit"]');
    if (btn && btn.disabled) return;
    const input = form.querySelector("input[name='passcode']");
    if (btn) btn.disabled = true;
    try {
      const { ok } = await api.security.verifyPasscode(input.value);
      if (!ok) {
        showLockError("Incorrect passcode");
        input.select();
        return;
      }
      input.value = "";
      await unlock();
    } catch (e) {
      showLockError(e.message);
    } finally {
      if (btn) btn.disabled = false;
    }
  });
}

function showLockError(msg) {
  const el = $("#lock-error");
  el.textContent = msg;
  el.hidden = false;
}

export function lockApp() {
  if (!state.passcodeSet || state.locked) return;
  state.locked = true;
  state.unlocked = false;
  stopSyncLive();
  stopTransferPolling();
  cancelSearchTimer();
  nextRenderSeq();
  closeViewer();
  closeAllPopovers();
  closeModal();
  closeSecurityModal();
  closeAboutModal();
  closeHealthModal();
  resetUpdateUi();
  clearInspector();
  resetAutoMountSession();
  const lockReq = api.security.lock().catch(() => {}); // gate the API server-side too
  // A locked session must not leave the drive readable in Explorer —
  // unmount it now and re-mount on unlock. Chain lockReq too because
  // POST /security/lock also unmounts server-side.
  if ((state.mount && state.mount.mounted) || isAutoMountInFlight()) {
    state.remountOnUnlock = true;
    const unmountReq = api.mount
      .unmount()
      .then((st) => { state.mount = st; })
      .catch(() => {});
    pendingLockUnmount = Promise.all([lockReq, unmountReq]);
  } else {
    pendingLockUnmount = lockReq;
  }
  state.storageWarned = false; // warn again after the next unlock
  $("#lock-error").hidden = true;
  showShell("lock");
  setTimeout(() => {
    const input = $("#lock-form input[name='passcode']");
    if (input) { input.value = ""; input.focus(); }
  }, 0);
}

async function unlock() {
  state.locked = false;
  state.unlocked = true;
  $("#lock-error").hidden = true;
  markActivity();
  const signedIn = await refreshAuth({ deferAutoMount: true });
  if (signedIn && !state.locked) void remountAfterUnlock();
  if (state.afterUnlock === "security" && !state.locked) openSecurityModal();
  state.afterUnlock = null;
}

// Re-mount the drive that auto-lock unmounted, or mount automatically when
// the opt-in "auto-mount on unlock" setting is enabled.
async function remountAfterUnlock() {
  if (state.locked) return;
  const wasMounted = !!state.remountOnUnlock;
  state.remountOnUnlock = false;
  if (!wasMounted && !state.autoMount) return;
  await maybeAutoMount({
    force: wasMounted,
    waitFor: pendingLockUnmount,
    reason: wasMounted ? "remount" : "unlock",
  });
}

// Warn once per login / unlock when the bookmarked library is near or over the
// configured storage limit.
export async function maybeWarnStorage() {
  if (state.storageWarned) return;
  let usage;
  try {
    usage = await api.settings.getStorageUsage();
  } catch {
    return;
  }
  state.storageUsage = usage;
  if (usage.limit_bytes <= 0 || !(usage.over || usage.low)) return;
  state.storageWarned = true;
  const used = humanSize(usage.used_bytes);
  const limit = humanSize(usage.limit_bytes);
  toast(
    usage.over
      ? `⚠️ Storage limit reached: ${used} of ${limit} used. New uploads are blocked.`
      : `⚠️ Storage almost full: ${used} of ${limit} used.`,
  );
}

export function bindActivityTracking() {
  for (const evt of ["mousemove", "mousedown", "keydown", "wheel", "touchstart"]) {
    document.addEventListener(evt, markActivity, { passive: true });
  }
  setInterval(checkAutoLock, 5000);
}

function markActivity() {
  state.lastActivity = Date.now();
}

async function checkAutoLock() {
  if (autoLockChecking || !state.passcodeSet || state.locked || state.lockTimeoutMinutes <= 0) {
    return;
  }
  if (Date.now() - state.lastActivity <= state.lockTimeoutMinutes * 60000) return;
  autoLockChecking = true;
  try {
    // GUI-idle past the timeout — don't kill active in-app/VLC playback or mount I/O.
    if (await mediaStreaming()) return;
    if (await mountActive()) return;
    if (!state.passcodeSet || state.locked || state.lockTimeoutMinutes <= 0) return;
    if (Date.now() - state.lastActivity <= state.lockTimeoutMinutes * 60000) return;
    lockApp();
  } finally {
    autoLockChecking = false;
  }
}

// True while the mounted drive is being actively read, so auto-lock (which
// unmounts it) holds off until the drive is genuinely idle.
async function mountActive() {
  if (!(state.mount && state.mount.mounted)) return false;
  try {
    const { active } = await api.mount.activity();
    return !!active;
  } catch {
    return false;
  }
}

// True while media is actively playing, so auto-lock holds off. The
// built-in player is judged locally by its element; VLC (no in-app element)
// is judged by the server's live-producer signal, which clears on pause/teardown.
async function mediaStreaming() {
  const viewer = $("#viewer");
  if (viewer && !viewer.hidden) {
    const el = viewer.querySelector("video, audio");
    if (el) return !el.paused && !el.ended;
  }
  try {
    const { active } = await api.streamsActive();
    return !!active;
  } catch {
    return false;
  }
}

export function bindSecurity() {
  const modal = $("#security-modal");
  modal.addEventListener("click", (ev) => {
    if (ev.target.matches("[data-security-dismiss]")) {
      closeSecurityModal();
      return;
    }
    const tabBtn = ev.target.closest?.("[data-pref-tab]");
    if (tabBtn) {
      selectPreferencesTab(tabBtn.dataset.prefTab);
      return;
    }
    if (ev.target.closest?.("#sec-open-health")) {
      closeSecurityModal();
      void openHealthModal();
    }
  });
  const nav = $("#security-modal .prefs-nav");
  if (nav) {
    nav.addEventListener("keydown", (ev) => {
      const current = ev.target.closest?.("[data-pref-tab]");
      if (!current) return;
      const idx = PREF_TABS.indexOf(current.dataset.prefTab);
      if (idx === -1) return;
      let nextIdx = -1;
      if (ev.key === "ArrowDown" || ev.key === "ArrowRight") nextIdx = (idx + 1) % PREF_TABS.length;
      else if (ev.key === "ArrowUp" || ev.key === "ArrowLeft") nextIdx = (idx - 1 + PREF_TABS.length) % PREF_TABS.length;
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = PREF_TABS.length - 1;
      if (nextIdx === -1) return;
      ev.preventDefault();
      const nextTab = selectPreferencesTab(PREF_TABS[nextIdx]);
      $(`#pref-tab-${nextTab}`)?.focus?.();
    });
  }
  $("#sec-save-passcode").addEventListener("click", onSavePasscode);
  $("#sec-disable-passcode").addEventListener("click", onDisablePasscode);
  $("#sec-save").addEventListener("click", onSaveSecurity);
  bindSyncModal();
}

export async function openSecurityModal({ tab = "security" } = {}) {
  const seq = ++secOpenSeq;
  let status;
  try {
    [status, state.authPersistence, state.storageLimit, state.storageUsage] =
      await Promise.all([
        api.security.status(),
        api.settings.getAuthPersistence(),
        api.settings.getStorageLimit(),
        api.settings.getStorageUsage(),
        loadPreferredPlayer(),
        loadAutoMount(),
        initMount(),
        loadSyncStatus(),
      ]);
  } catch (e) {
    if (seq === secOpenSeq && !state.locked) toast(`Failed to load security: ${e.message}`);
    return;
  }
  if (seq !== secOpenSeq || state.locked) return;
  state.passcodeSet = status.passcode_set;
  state.lockTimeoutMinutes = status.lock_timeout_minutes;
  renderSecurityModal();
  const chosenTab = selectPreferencesTab(tab);
  $("#security-modal").hidden = false;
  setTimeout(() => {
    if (seq === secOpenSeq && !state.locked && !$("#security-modal").hidden) {
      focusPreferencesTab(chosenTab);
    }
  }, 0);
}

function renderSecurityModal() {
  const set = state.passcodeSet;
  const p = state.authPersistence;
  const statusEl = $("#sec-passcode-status");
  statusEl.textContent = set ? "Enabled" : "Disabled";
  statusEl.classList.toggle("on", set);
  $("#sec-current-wrap").hidden = !set;
  $("#sec-save-passcode").textContent = set ? "Change" : "Enable";
  $("#sec-disable-passcode").hidden = !set;
  $("#sec-lock-row").hidden = !set;
  $("#sec-lock-timeout").value = String(state.lockTimeoutMinutes);
  $("#sec-current").value = "";
  $("#sec-new").value = "";
  $("#sec-confirm").value = "";
  $("#sec-error").hidden = true;
  $("#sec-login-days").value = String(p.days);
  const loginLast = $("#sec-login-last");
  if (p.last_login_iso) {
    const code = document.createElement("code");
    code.textContent = p.last_login_iso.slice(0, 19).replace("T", " ");
    loginLast.replaceChildren("Last login: ", code);
  } else {
    loginLast.textContent = "No login recorded yet.";
  }
  const limitBytes = state.storageLimit?.limit_bytes ?? 0;
  $("#sec-storage-limit").value = String(Math.round(limitBytes / 1024 ** 3));
  const usage = state.storageUsage;
  $("#sec-storage-usage").textContent = usage
    ? usage.limit_bytes > 0
      ? `Used ${humanSize(usage.used_bytes)} of ${humanSize(usage.limit_bytes)}.`
      : `Used ${humanSize(usage.used_bytes)} (no limit set).`
    : "";
  renderPlayerSettings();
  renderMountSettings();
  renderSyncModal();
}

function renderMountSettings() {
  const cb = $("#sec-auto-mount");
  if (!cb) return;
  const st = state.mount || { available: false, mounted: false, mountpoint: null };
  const enabled = !!state.autoMount;
  cb.checked = enabled;
  cb.disabled = !st.available && !enabled;

  const badge = $("#sec-mount-status");
  if (badge) {
    if (st.mounted) badge.textContent = "Mounted";
    else if (!st.available) badge.textContent = "Unavailable";
    else badge.textContent = enabled ? "Auto" : "Off";
    badge.classList.toggle("on", !!(st.mounted || (st.available && enabled)));
  }

  const meta = $("#sec-mount-meta");
  if (meta) {
    if (!st.available) {
      meta.textContent = "Mount driver not detected. Install WinFsp (Windows) or FUSE (Linux/macOS) to use drive mount.";
    } else if (st.mounted) {
      meta.textContent = `Currently mounted at ${st.mountpoint}.`;
    } else {
      const target = st.default_mountpoint || "T:";
      meta.textContent = `Target mountpoint: ${target}. Fails gracefully with a notification if busy.`;
    }
  }
}

function renderPlayerSettings() {
  const sel = $("#sec-preferred-player");
  if (!sel) return;
  const { options, selectedValue, effectivePlayer, fallbackNotice } = buildPlayerSelectOptions(
    state.preferredPlayer,
    state.externalPlayers,
  );
  const nodes = options.map(({ value, label, disabled }) => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = label;
    opt.disabled = disabled;
    return opt;
  });
  sel.replaceChildren(...nodes);
  sel.value = selectedValue;

  const badge = $("#sec-player-status");
  if (badge) {
    const shortLabels = {
      builtin: "Built-in",
      vlc: "VLC",
      frame: "Frame",
      mpv: "mpv",
      iina: "IINA",
    };
    badge.textContent = shortLabels[effectivePlayer] || "Built-in";
    badge.classList.toggle("on", effectivePlayer !== "builtin");
  }
  const meta = $("#sec-player-meta");
  if (meta) {
    if (fallbackNotice) {
      meta.textContent = fallbackNotice;
    } else {
      const installed = EXTERNAL_PLAYER_ORDER
        .filter((id) => !!state.externalPlayers?.[id])
        .map((id) => PLAYER_LABELS[id]);
      meta.textContent = installed.length
        ? `Detected on this device: ${installed.join(", ")}.`
        : "No external players detected; using Built-in media player.";
    }
  }
}

export function closeSecurityModal() {
  secOpenSeq++;
  $("#security-modal").hidden = true;
  const errEl = $("#sec-error");
  if (errEl) errEl.hidden = true;
  clearPrunePanel();
  const pass = $("#sec-sync-passphrase");
  if (pass) pass.value = "";
  const confirm = $("#sec-sync-passphrase-confirm");
  if (confirm) confirm.value = "";
}

function showSecError(msg) {
  const el = $("#sec-error");
  el.textContent = msg;
  el.hidden = false;
}

async function onSavePasscode() {
  const btn = $("#sec-save-passcode");
  if (btn.disabled) return;
  const current = $("#sec-current").value;
  const next = $("#sec-new").value;
  const confirm = $("#sec-confirm").value;
  if (next.length < 4) { showSecError("Passcode must be at least 4 characters"); return; }
  if (next !== confirm) { showSecError("Passcodes do not match"); return; }
  btn.disabled = true;
  try {
    await api.security.setPasscode(next, state.passcodeSet ? current : null);
    if (state.locked) return;
    state.passcodeSet = true;
    state.unlocked = true; // active session stays unlocked after enabling
    renderSecurityModal();
    updateLockControls();
    markActivity();
    toast("Passcode saved");
  } catch (e) {
    if (!state.locked) showSecError(e.message);
  } finally {
    btn.disabled = false;
  }
}

async function onDisablePasscode() {
  const btn = $("#sec-disable-passcode");
  if (btn.disabled) return;
  const current = $("#sec-current").value;
  if (!current) { showSecError("Enter your current passcode to disable"); return; }
  btn.disabled = true;
  try {
    await api.security.disablePasscode(current);
    if (state.locked) return;
    state.passcodeSet = false;
    state.locked = false;
    renderSecurityModal();
    updateLockControls();
    toast("Passcode disabled");
  } catch (e) {
    if (!state.locked) showSecError(e.message);
  } finally {
    btn.disabled = false;
  }
}

export async function onSaveSecurity() {
  const btn = $("#sec-save");
  if (btn.disabled) return;
  const errEl = $("#sec-error");
  if (errEl) errEl.hidden = true;
  const days = Number.parseInt($("#sec-login-days").value, 10);
  if (Number.isNaN(days) || days < 0 || days > 365) {
    selectPreferencesTab("security");
    showSecError("Days must be between 0 and 365");
    $("#sec-login-days")?.focus?.();
    return;
  }
  const limitGb = Number.parseInt($("#sec-storage-limit").value, 10);
  if (Number.isNaN(limitGb) || limitGb < 0) {
    selectPreferencesTab("storage");
    showSecError("Storage limit must be 0 or more GB");
    $("#sec-storage-limit")?.focus?.();
    return;
  }
  btn.disabled = true;
  let stage = "security";
  try {
    if (state.passcodeSet) {
      const minutes = Number.parseInt($("#sec-lock-timeout").value, 10) || 0;
      const st = await api.security.setLockTimeout(minutes);
      state.lockTimeoutMinutes = st.lock_timeout_minutes;
    }
    await api.settings.setAuthPersistence(days);
    state.authPersistence = { ...state.authPersistence, days };
    stage = "storage";
    state.storageLimit = await api.settings.setStorageLimit(limitGb * 1024 ** 3);
    state.storageWarned = false; // re-evaluate against the new limit
    stage = "playback";
    const playerSel = $("#sec-preferred-player");
    if (playerSel) {
      const savedPlayer = await api.settings.setPreferredPlayer(playerSel.value || "builtin");
      state.preferredPlayer = savedPlayer.player;
      state.externalPlayers = Object.fromEntries(
        EXTERNAL_PLAYER_ORDER.map((id) => [id, !!savedPlayer.available?.[id]]),
      );
    }
    const autoMountCb = $("#sec-auto-mount");
    if (autoMountCb) {
      const savedMount = await api.settings.setAutoMount(!!autoMountCb.checked);
      state.autoMount = !!savedMount?.enabled;
    }
    stage = "sync";
    const syncSaved = await saveSyncSettings();
    if (!syncSaved || state.locked) {
      if (!state.locked) {
        selectPreferencesTab("sync");
        focusPreferencesTab("sync");
      }
      return;
    }
    markActivity();
    closeSecurityModal();
    renderInspector();
    toast("Security settings saved");
  } catch (e) {
    if (!state.locked) {
      selectPreferencesTab(stage);
      showSecError(e.message);
    }
  } finally {
    btn.disabled = false;
  }
}
