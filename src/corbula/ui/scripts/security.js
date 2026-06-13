import { api } from "/scripts/api.js";
import { $, state, toast, humanSize, escapeHTML } from "/scripts/core.js";
import { closeAllPopovers } from "/scripts/navigation.js";
import { closeModal } from "/scripts/modal.js";
import { showShell, refreshAuth } from "/scripts/auth.js";
import {
  loadSyncStatus,
  renderSyncModal,
  bindSyncModal,
  saveSyncSettings,
} from "/scripts/sync.js";

/* -------- Security & app lock -------- */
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
    const input = ev.target.querySelector("input[name='passcode']");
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
  api.security.lock().catch(() => {}); // gate the API server-side too
  // A locked session must not leave the drive readable in Explorer —
  // unmount it now and re-mount on unlock. Fire-and-forget (off-loop server-side).
  if (state.mount && state.mount.mounted) {
    state.remountOnUnlock = true;
    api.mount
      .unmount()
      .then((st) => { state.mount = st; })
      .catch(() => {});
  }
  state.storageWarned = false; // warn again after the next unlock
  closeAllPopovers();
  closeModal();
  closeSecurityModal();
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
  await refreshAuth();
  await remountAfterUnlock();
  if (state.afterUnlock === "security") openSecurityModal();
  state.afterUnlock = null;
}

// re-mount the drive that auto-lock unmounted. The server re-uses the
// persisted drive letter, so no argument is needed.
async function remountAfterUnlock() {
  if (!state.remountOnUnlock) return;
  state.remountOnUnlock = false;
  try {
    state.mount = await api.mount.mount();
    if (state.mount.mounted) toast(`Drive re-mounted at ${state.mount.mountpoint}`);
  } catch (e) {
    toast(`Re-mount failed: ${e.message}`);
  }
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
  if (!state.passcodeSet || state.locked || state.lockTimeoutMinutes <= 0) return;
  if (Date.now() - state.lastActivity <= state.lockTimeoutMinutes * 60000) return;
  // To refactor ##TODO
  // GUI-idle past the timeout — but don't kill an active in-app/VLC playback
  if (await mediaStreaming()) return;
  if (await mountActive()) return;
  lockApp();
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
  $("#security-modal").addEventListener("click", (ev) => {
    if (ev.target.matches("[data-security-dismiss]")) closeSecurityModal();
  });
  $("#sec-save-passcode").addEventListener("click", onSavePasscode);
  $("#sec-disable-passcode").addEventListener("click", onDisablePasscode);
  $("#sec-save").addEventListener("click", onSaveSecurity);
  bindSyncModal();
}

export async function openSecurityModal() {
  let status;
  try {
    [status, state.authPersistence, state.storageLimit, state.storageUsage] =
      await Promise.all([
        api.security.status(),
        api.settings.getAuthPersistence(),
        api.settings.getStorageLimit(),
        api.settings.getStorageUsage(),
        loadSyncStatus(),
      ]);
  } catch (e) {
    toast(`Failed to load security: ${e.message}`);
    return;
  }
  state.passcodeSet = status.passcode_set;
  state.lockTimeoutMinutes = status.lock_timeout_minutes;
  renderSecurityModal();
  $("#security-modal").hidden = false;
  setTimeout(() => $("#sec-new").focus(), 0);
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
  $("#sec-login-last").innerHTML = p.last_login_iso
    ? `Last login: <code>${escapeHTML(p.last_login_iso.slice(0, 19).replace("T", " "))}</code>`
    : "No login recorded yet.";
  const limitBytes = state.storageLimit?.limit_bytes ?? 0;
  $("#sec-storage-limit").value = String(Math.round(limitBytes / 1024 ** 3));
  const usage = state.storageUsage;
  $("#sec-storage-usage").textContent = usage
    ? usage.limit_bytes > 0
      ? `Used ${humanSize(usage.used_bytes)} of ${humanSize(usage.limit_bytes)}.`
      : `Used ${humanSize(usage.used_bytes)} (no limit set).`
    : "";
  renderSyncModal();
}

export function closeSecurityModal() {
  $("#security-modal").hidden = true;
}

function showSecError(msg) {
  const el = $("#sec-error");
  el.textContent = msg;
  el.hidden = false;
}

async function onSavePasscode() {
  const current = $("#sec-current").value;
  const next = $("#sec-new").value;
  const confirm = $("#sec-confirm").value;
  if (next.length < 4) { showSecError("Passcode must be at least 4 characters"); return; }
  if (next !== confirm) { showSecError("Passcodes do not match"); return; }
  try {
    await api.security.setPasscode(next, state.passcodeSet ? current : null);
    state.passcodeSet = true;
    state.unlocked = true; // active session stays unlocked after enabling
    renderSecurityModal();
    updateLockControls();
    markActivity();
    toast("Passcode saved");
  } catch (e) {
    showSecError(e.message);
  }
}

async function onDisablePasscode() {
  const current = $("#sec-current").value;
  if (!current) { showSecError("Enter your current passcode to disable"); return; }
  try {
    await api.security.disablePasscode(current);
    state.passcodeSet = false;
    state.locked = false;
    renderSecurityModal();
    updateLockControls();
    toast("Passcode disabled");
  } catch (e) {
    showSecError(e.message);
  }
}

async function onSaveSecurity() {
  const days = Number.parseInt($("#sec-login-days").value, 10);
  if (Number.isNaN(days) || days < 0 || days > 365) {
    showSecError("Days must be between 0 and 365");
    return;
  }
  const limitGb = Number.parseInt($("#sec-storage-limit").value, 10);
  if (Number.isNaN(limitGb) || limitGb < 0) {
    showSecError("Storage limit must be 0 or more GB");
    return;
  }
  try {
    if (state.passcodeSet) {
      const minutes = Number.parseInt($("#sec-lock-timeout").value, 10) || 0;
      const st = await api.security.setLockTimeout(minutes);
      state.lockTimeoutMinutes = st.lock_timeout_minutes;
    }
    await api.settings.setAuthPersistence(days);
    state.authPersistence = { ...state.authPersistence, days };
    state.storageLimit = await api.settings.setStorageLimit(limitGb * 1024 ** 3);
    state.storageWarned = false; // re-evaluate against the new limit
    await saveSyncSettings();
    markActivity();
    closeSecurityModal();
    toast("Security settings saved");
  } catch (e) {
    showSecError(e.message);
  }
}
