import { api } from "/scripts/api.js";
import { $, state, toast, hasAnySelection } from "/scripts/core.js";
import { openModal } from "/scripts/modal.js";

/* -------- Cross-machine folder sync -------- */
// The structure WAL lives in a private sync channel or Saved Messages. Local
// mutations are debounced and pushed by the backend SyncWorker; the UI pulls on
// login/unlock, conservatively on window focus (cooldown-gated), and manually.

export const FOCUS_PULL_COOLDOWN_MS = 90_000;
export const AUTO_SYNC_CHANNEL_VALUE = "__auto__";
const AUTO_SYNC_CHANNEL_TITLE = "Corbula Sync";
const STATUS_POLL_COOLDOWN_MS = 5_000;

let lastKnownEpoch = null;
let lastPrunePlan = null;
let lastPullAt = 0;
let lastStatusCheckAt = 0;
let syncInFlight = false;
let focusCheckInFlight = false;
let syncSession = 0;
let lastUiSyncError = null;
let statusRefreshTimer = null;
let autoGcPref = true;

export function clearPrunePanel() {
  lastPrunePlan = null;
  const panel = $("#sec-sync-prune-panel");
  if (panel) {
    panel.hidden = true;
    panel.replaceChildren();
  }
}

export function stopSyncLive() {
  syncSession++;
  syncInFlight = false;
  focusCheckInFlight = false;
  if (statusRefreshTimer !== null) {
    clearTimeout(statusRefreshTimer);
    statusRefreshTimer = null;
  }
}

export function resetSyncState() {
  stopSyncLive();
  lastKnownEpoch = null;
  lastPullAt = 0;
  lastStatusCheckAt = 0;
  lastUiSyncError = null;
  autoGcPref = true;
  state.syncEnabled = false;
  state.syncStatus = null;
  clearPrunePanel();
  renderSyncIndicator();
}

export function summarizeSyncIndicator(st, { syncing = false, uiError = null } = {}) {
  if (!st || !st.enabled) {
    return { visible: false, text: "Sync off", tone: "off", title: "Folder sync disabled" };
  }
  if (syncing || st.syncing) {
    return { visible: true, text: "Syncing…", tone: "syncing", title: "Syncing with Telegram…" };
  }
  if (st.encrypted && !st.has_passphrase) {
    return {
      visible: true,
      text: "Key missing",
      tone: "warn",
      title: "Sync passphrase missing — click to open Security settings",
    };
  }
  const errMsg = st.last_error || uiError;
  if (errMsg) {
    return {
      visible: true,
      text: "Sync error",
      tone: "error",
      title: `Sync error: ${errMsg} — click to retry`,
    };
  }
  const pending = Number(st.pending_ops) || 0;
  if (pending > 0) {
    return {
      visible: true,
      text: `${pending} pending`,
      tone: "pending",
      title: `${pending} local change${pending === 1 ? "" : "s"} pending upload — click to sync now`,
    };
  }
  const when = st.last_synced_at
    ? `Last synced ${st.last_synced_at.slice(0, 19).replace("T", " ")} UTC`
    : "Folder sync enabled";
  return {
    visible: true,
    text: "Synced",
    tone: "synced",
    title: `${when} · Click to sync now`,
  };
}

export function renderSyncIndicator() {
  const btn = $("#sync-btn");
  if (!btn) return;
  const info = summarizeSyncIndicator(state.syncStatus, {
    syncing: syncInFlight,
    uiError: lastUiSyncError,
  });
  btn.hidden = !info.visible;
  btn.title = info.title;
  btn.classList.remove("synced", "syncing", "pending", "warn", "error");
  if (info.visible) btn.classList.add(info.tone);
  const label = $("#sync-label");
  if (label) label.textContent = info.text;
}

export function scheduleSyncStatusRefresh(delayMs = 3200, attemptsLeft = 2) {
  if (!state.syncEnabled || state.locked) return;
  if (statusRefreshTimer !== null) clearTimeout(statusRefreshTimer);
  const session = syncSession;
  statusRefreshTimer = setTimeout(async () => {
    statusRefreshTimer = null;
    if (session !== syncSession || state.locked || !state.syncEnabled) return;
    await loadSyncStatus();
    if (
      attemptsLeft > 0 &&
      session === syncSession &&
      !state.locked &&
      state.syncEnabled &&
      state.syncStatus &&
      !state.syncStatus.last_error &&
      (state.syncStatus.syncing || state.syncStatus.pending_ops > 0)
    ) {
      scheduleSyncStatusRefresh(3000, attemptsLeft - 1);
    }
  }, delayMs);
}

async function isUiBusyForSync() {
  const { isFolderOpBusy } = await import("/scripts/content.js");
  return (
    !$("#modal-root").hidden ||
    !$("#security-modal").hidden ||
    !$("#context-menu").hidden ||
    !$("#context-submenu").hidden ||
    !$("#viewer").hidden ||
    isFolderOpBusy() ||
    hasAnySelection()
  );
}

async function pushNow({ silent = true } = {}) {
  try {
    const res = await api.sync.push();
    if (!res || !res.ok) {
      lastUiSyncError = (res && res.detail) || "unavailable";
      if (!silent) toast(`Sync push failed: ${lastUiSyncError}`);
      return res;
    }
    lastUiSyncError = null;
    return res;
  } catch (e) {
    lastUiSyncError = e.message;
    if (!silent) toast(`Sync push failed: ${e.message}`);
    return null;
  }
}

async function refreshLibraryAfterSync(epochReplaced = false, { reloadDialogs = false } = {}) {
  // Imported lazily to avoid an import cycle (history → sync → sidebar → history).
  if (epochReplaced) {
    const { clearHistory } = await import("/scripts/history.js");
    clearHistory();
  }
  const {
    loadFolders,
    loadDialogs,
    reloadChannelPrefs,
    loadTagsAndSmartViews,
    highlightSidebar,
  } = await import("/scripts/sidebar.js");
  const { renderView, paintItems, refreshHomeIfOpen, refreshSearchIfOpen } = await import("/scripts/content.js");
  const { navigate } = await import("/scripts/navigation.js");
  await Promise.all([
    loadFolders(undefined, { refreshHome: false }),
    reloadDialogs
      ? loadDialogs(true).catch(() => reloadChannelPrefs({ refreshHome: false }))
      : reloadChannelPrefs({ refreshHome: false }),
    loadTagsAndSmartViews(),
  ]);
  highlightSidebar();
  if (state.view && state.view.kind === "folder") {
    if (!state.folders.some((f) => f.id === state.view.id)) {
      navigate({ kind: "place", id: "home", title: "Home" });
      return;
    }
    await renderView();
  } else if (state.view && state.view.kind === "chat") {
    const v = $("#view");
    const top = v ? v.scrollTop : 0;
    paintItems();
    if (v) v.scrollTop = top;
  }
  refreshHomeIfOpen();
  refreshSearchIfOpen();
}

// Pull remote segments, merge them, and refresh the UI if anything changed.
export async function pullSync({ silent = true, reloadDialogs = false } = {}) {
  if (!state.syncEnabled) return null;
  let res;
  try {
    res = await api.sync.pull();
  } catch (e) {
    lastUiSyncError = e.message;
    renderSyncIndicator();
    if (!silent) toast(`Sync pull failed: ${e.message}`);
    return null;
  }
  if (!res || !res.ok) {
    lastUiSyncError = (res && res.detail) || "unavailable";
    renderSyncIndicator();
    if (!silent) toast(`Sync pull failed: ${lastUiSyncError}`);
    return res;
  }
  lastUiSyncError = null;
  lastPullAt = Date.now();
  const epochReplaced =
    (lastKnownEpoch != null && res.epoch > lastKnownEpoch) ||
    (res.changed && res.applied === 0);
  if (res.epoch != null) lastKnownEpoch = res.epoch;
  if (!res.changed && res.applied <= 0) return res;
  await refreshLibraryAfterSync(epochReplaced, { reloadDialogs });
  if (!silent) {
    toast(
      res.applied > 0
        ? `Synced ${res.applied} change${res.applied === 1 ? "" : "s"}`
        : "Synced latest folder structure",
    );
  }
  return res;
}

// Remind the user to prune the append-only WAL when the sync chat holds more
// than the threshold. Skipped automatically on Auto-GC channels; best-effort.
export async function maybeWarnSyncSegments() {
  if (state.locked) return;
  const st = state.syncStatus;
  if (st && !st.enabled) return;
  if (st && st.warn_threshold === 0) return;
  if (st?.auto_gc_supported && st?.auto_gc_enabled) return;
  const session = syncSession;
  let info;
  try {
    info = await api.sync.segmentCount();
  } catch {
    return;
  }
  if (session !== syncSession || state.locked) return;
  if (!info || !info.over) return;
  toast(
    `⚠️ More than ${info.threshold} folder-sync files in your Telegram channel. ` +
      `Open Settings → Security → Prepare safe prune to consolidate and clean old files safely.`,
  );
}

// Load sync status into state (called on login and when opening Settings).
export async function loadSyncStatus() {
  const session = syncSession;
  try {
    const st = await api.sync.status();
    if (session !== syncSession) return;
    state.syncStatus = st;
    state.syncEnabled = !!st.enabled;
    lastStatusCheckAt = Date.now();
    if (st.epoch != null) lastKnownEpoch = st.epoch;
    if (!st.last_error && st.pending_ops === 0) {
      lastUiSyncError = null;
    }
  } catch {
    if (session !== syncSession) return;
    state.syncStatus = null;
    state.syncEnabled = false;
  }
  renderSyncIndicator();
}

// On a signed-in launch / unlock: learn whether sync is on, pull, then flush
// any leftover pending ops best-effort.
export async function initSync() {
  const session = syncSession;
  await loadSyncStatus();
  if (session !== syncSession || !state.syncEnabled || state.locked || syncInFlight) return;
  syncInFlight = true;
  renderSyncIndicator();
  try {
    await pullSync();
    if (session === syncSession && !state.locked && state.syncStatus?.pending_ops > 0) {
      await pushNow();
    }
    if (session === syncSession && !state.locked) {
      await loadSyncStatus();
    }
  } finally {
    if (session === syncSession) {
      syncInFlight = false;
      renderSyncIndicator();
    }
  }
  if (session === syncSession && !state.locked && state.syncEnabled) {
    await maybeWarnSyncSegments();
  }
}

// Event-driven focus pull with cooldown so two machines left open stay aligned
// without periodic polling against Telegram.
export async function triggerFocusPull({ now = Date.now(), force = false } = {}) {
  if (!state.syncEnabled || state.locked || document.hidden || syncInFlight || focusCheckInFlight) {
    return null;
  }
  if ($("#app-shell")?.hidden) return null;
  if (state.syncStatus?.encrypted && !state.syncStatus?.has_passphrase) return null;
  const session = syncSession;
  focusCheckInFlight = true;
  try {
    if (await isUiBusyForSync()) return null;
    if (session !== syncSession || !state.syncEnabled || state.locked || document.hidden || syncInFlight) {
      return null;
    }
    if (!force && now - lastPullAt < FOCUS_PULL_COOLDOWN_MS) {
      if (now - lastStatusCheckAt >= STATUS_POLL_COOLDOWN_MS) {
        lastStatusCheckAt = Math.max(lastStatusCheckAt, now);
        await loadSyncStatus();
      }
      return null;
    }
    lastPullAt = Math.max(lastPullAt, now);
    syncInFlight = true;
    renderSyncIndicator();
    try {
      const res = await pullSync({ silent: true });
      if (session === syncSession && !state.locked) {
        await loadSyncStatus();
      }
      return res;
    } finally {
      if (session === syncSession) {
        syncInFlight = false;
        renderSyncIndicator();
      }
    }
  } finally {
    if (session === syncSession) focusCheckInFlight = false;
  }
}

export async function syncNow({ silent = false } = {}) {
  if (!state.syncEnabled || state.locked || syncInFlight) return null;
  if (state.syncStatus?.encrypted && !state.syncStatus?.has_passphrase) {
    const { openSecurityModal } = await import("/scripts/security.js");
    openSecurityModal({ tab: "sync" });
    return null;
  }
  const session = syncSession;
  syncInFlight = true;
  renderSyncIndicator();
  const modalBtn = $("#sec-sync-now");
  if (modalBtn) modalBtn.disabled = true;
  try {
    const pushRes = await pushNow({ silent });
    const pullRes = await pullSync({ silent });
    if (session === syncSession && !state.locked) {
      await loadSyncStatus();
      renderSyncModal();
      if (
        !silent &&
        pushRes?.ok &&
        pullRes?.ok &&
        !pushRes.segment_uploaded &&
        !pullRes.changed &&
        pullRes.applied <= 0
      ) {
        toast("Already in sync");
      }
    }
    return { pushRes, pullRes };
  } finally {
    if (session === syncSession) {
      syncInFlight = false;
      renderSyncIndicator();
    }
    if (modalBtn) modalBtn.disabled = !state.syncEnabled;
  }
}

export function bindSyncLive() {
  const btn = $("#sync-btn");
  if (btn) btn.addEventListener("click", () => { void syncNow({ silent: false }); });
  window.addEventListener("focus", () => { void triggerFocusPull(); });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") void triggerFocusPull();
  });
  renderSyncIndicator();
}

/* -------- Settings modal integration -------- */

export function buildSyncChannelOptions(
  currentChatId,
  dialogs = [],
  savedMessages = null,
  managedChatId = null,
  { syncEnabled = false } = {},
) {
  const savedId =
    savedMessages && savedMessages.chat_id != null ? String(savedMessages.chat_id) : null;
  const managedKey =
    managedChatId != null && managedChatId !== 0 && String(managedChatId) !== savedId
      ? String(managedChatId)
      : null;
  const offerAutoOption = !syncEnabled && currentChatId == null && managedKey == null;

  const options = [];
  if (offerAutoOption) {
    options.push({
      value: AUTO_SYNC_CHANNEL_VALUE,
      label: `${AUTO_SYNC_CHANNEL_TITLE} (Auto — private channel)`,
    });
  }
  options.push({ value: "", label: "Saved Messages" });

  const seen = new Set();
  if (savedId != null) seen.add(savedId);

  for (const d of dialogs || []) {
    if (d == null || d.chat_id == null) continue;
    const key = String(d.chat_id);
    if (seen.has(key)) continue;
    seen.add(key);
    const label = key === managedKey ? `${d.title} (Auto)` : String(d.title);
    options.push({ value: key, label });
  }

  if (managedKey != null && !seen.has(managedKey)) {
    seen.add(managedKey);
    options.push({ value: managedKey, label: `${AUTO_SYNC_CHANNEL_TITLE} (Auto)` });
  }

  let selectedValue = offerAutoOption ? AUTO_SYNC_CHANNEL_VALUE : "";
  if (currentChatId != null && currentChatId !== 0) {
    const key = String(currentChatId);
    if (key !== savedId) {
      selectedValue = key;
      if (!seen.has(key)) {
        options.push({ value: key, label: `Channel #${key}` });
      }
    }
  }
  return { options, selectedValue };
}

export function isChannelAutoGcSupported(
  selectedValue,
  st = state.syncStatus,
  dialogs = state.dialogs,
  savedMessages = state.savedMessages,
) {
  if (!selectedValue) return false;
  if (selectedValue === AUTO_SYNC_CHANNEL_VALUE) return true;
  const savedId =
    savedMessages && savedMessages.chat_id != null ? String(savedMessages.chat_id) : null;
  if (savedId && selectedValue === savedId) return false;
  const managedKey = st?.managed_chat_id != null ? String(st.managed_chat_id) : null;
  if (managedKey && selectedValue === managedKey) return true;
  if (st && st.chat_id != null && String(st.chat_id) === selectedValue && st.auto_gc_supported) {
    return true;
  }
  return (dialogs || []).some(
    (d) => d != null && d.chat_id != null && !d.is_self && String(d.chat_id) === selectedValue,
  );
}

// Fill the target-channel <select> with Auto/Saved Messages + all owned channels
// (including hidden channels like Corbula Sync), selecting the active option.
function renderSyncChannelOptions(
  currentChatId,
  { managedChatId = state.syncStatus?.managed_chat_id ?? null, syncEnabled = !!state.syncStatus?.enabled } = {},
) {
  const sel = $("#sec-sync-channel");
  const { options, selectedValue } = buildSyncChannelOptions(
    currentChatId,
    state.dialogs,
    state.savedMessages,
    managedChatId,
    { syncEnabled },
  );
  const nodes = options.map(({ value, label }) => {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = label;
    return opt;
  });
  sel.replaceChildren(...nodes);
  sel.value = selectedValue;
}

export function updateSyncAutoGcControls() {
  const sel = $("#sec-sync-channel");
  const selectedValue = sel ? sel.value : "";
  const st = state.syncStatus;
  const supported = isChannelAutoGcSupported(selectedValue, st, state.dialogs);
  const autoGcActive = supported && autoGcPref;

  const autoCreateWrap = $("#sec-sync-auto-create-wrap");
  if (autoCreateWrap) {
    const hasDedicated =
      selectedValue !== "" && selectedValue !== AUTO_SYNC_CHANNEL_VALUE;
    autoCreateWrap.hidden = hasDedicated;
  }

  const cb = $("#sec-sync-auto-gc");
  if (cb) {
    cb.disabled = !supported;
    cb.checked = autoGcActive;
  }

  const statusEl = $("#sec-sync-auto-gc-status");
  if (statusEl) {
    statusEl.textContent = !supported ? "Unavailable" : autoGcActive ? "On" : "Off";
    statusEl.classList.toggle("on", autoGcActive);
  }

  const note = $("#sec-sync-auto-gc-note");
  if (note) {
    if (!supported) {
      note.textContent =
        "Auto-clean requires a private sync channel. Use Safe Prune below or switch to Corbula Sync.";
    } else if (autoGcActive) {
      note.textContent =
        "Automatically compacts and cleans old sync files in the background.";
    } else {
      note.textContent =
        "Auto-clean is off. Use Warn threshold and Safe Prune below to manage old sync files manually.";
    }
  }

  const warnWrap = $("#sec-sync-warn-wrap");
  if (warnWrap) warnWrap.hidden = autoGcActive;
  const pruneBtn = $("#sec-sync-prune");
  if (pruneBtn) pruneBtn.hidden = autoGcActive;
  const panel = $("#sec-sync-prune-panel");
  if (panel) {
    if (autoGcActive) panel.hidden = true;
    else if (lastPrunePlan) renderPrunePanel(lastPrunePlan);
  }
}

export function syncEncryptionBadge(st) {
  if (!st || !st.encrypted) return { text: "Off", on: false, warn: false };
  if (!st.has_passphrase) return { text: "Key missing", on: false, warn: true };
  return { text: "AES-256-GCM", on: true, warn: false };
}

export function syncChannelLabel(chatId, dialogs = state.dialogs) {
  if (chatId == null || chatId === 0) return "Saved Messages";
  if (state.savedMessages && chatId === state.savedMessages.chat_id) return "Saved Messages";
  const match = (dialogs || []).find((d) => d && d.chat_id === chatId);
  if (match) return String(match.title);
  if (state.syncStatus?.managed_chat_id === chatId) return AUTO_SYNC_CHANNEL_TITLE;
  return `Channel #${chatId}`;
}

export function formatPruneCopyText(plan, channelLabel) {
  const lines = [
    `Corbula Sync Prune Plan (${channelLabel})`,
    `KEEP checkpoint: ${plan.checkpoint.file_name} (msg #${plan.checkpoint.message_id})`,
  ];
  if (!plan.prunable.length) {
    lines.push("SAFE TO DELETE: none (already compact)");
  } else {
    lines.push(`SAFE TO DELETE manually in Telegram (${plan.prunable.length} file(s)):`);
    for (const seg of plan.prunable) {
      lines.push(`- ${seg.file_name} (msg #${seg.message_id})`);
    }
  }
  return lines.join("\n");
}

async function copyTextToClipboard(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fallback below */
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

export function renderPrunePanel(plan) {
  const panel = $("#sec-sync-prune-panel");
  if (!panel) return;
  lastPrunePlan = plan || null;
  if (!plan) {
    panel.hidden = true;
    panel.replaceChildren();
    return;
  }
  const channel = syncChannelLabel(plan.chat_id);
  const keepLine = document.createElement("div");
  keepLine.className = "sync-prune-keep";
  const keepLabel = document.createElement("strong");
  keepLabel.textContent = "Keep checkpoint: ";
  const keepCode = document.createElement("code");
  keepCode.textContent = plan.checkpoint.file_name;
  keepLine.append(keepLabel, keepCode, ` (msg #${plan.checkpoint.message_id})`);

  const summary = document.createElement("div");
  summary.className = "sync-prune-summary";
  summary.textContent = plan.prunable_count
    ? `${plan.prunable_count} older sync file${plan.prunable_count === 1 ? "" : "s"} in ${channel} can now be deleted manually in Telegram:`
    : `No older sync files in ${channel} to delete — your sync log is already compact.`;

  const children = [keepLine, summary];

  if (plan.prunable.length) {
    const list = document.createElement("div");
    list.className = "sync-prune-list";
    for (const seg of plan.prunable) {
      const row = document.createElement("div");
      row.className = "sync-prune-row";
      const file = document.createElement("span");
      file.className = "sync-prune-file";
      file.textContent = seg.file_name;
      file.title = seg.file_name;
      const id = document.createElement("span");
      id.className = "sync-prune-id";
      id.textContent = `#${seg.message_id}`;
      row.append(file, id);
      list.appendChild(row);
    }
    children.push(list);
  }

  const actions = document.createElement("div");
  actions.className = "sync-prune-actions";
  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.textContent = "Copy list";
  copyBtn.addEventListener("click", async () => {
    const ok = await copyTextToClipboard(formatPruneCopyText(plan, channel));
    toast(ok ? "Prune checklist copied" : "Copy failed");
  });
  const dismissBtn = document.createElement("button");
  dismissBtn.type = "button";
  dismissBtn.textContent = "Dismiss";
  dismissBtn.addEventListener("click", clearPrunePanel);
  actions.append(copyBtn, dismissBtn);
  children.push(actions);

  panel.replaceChildren(...children);
  panel.hidden = false;
}

export function renderSyncModal() {
  const st = state.syncStatus;
  const statusEl = $("#sec-sync-status");
  const enabled = !!(st && st.enabled);
  statusEl.textContent = enabled ? "On" : "Off";
  statusEl.classList.toggle("on", enabled);
  $("#sec-sync-enabled").checked = enabled;
  $("#sec-sync-device").value = st ? st.device_name : "";
  $("#sec-sync-warn").value = st ? st.warn_threshold : "";
  autoGcPref = st ? st.auto_gc_enabled !== false : true;
  renderSyncChannelOptions(st ? st.chat_id : null, {
    managedChatId: st?.managed_chat_id ?? null,
    syncEnabled: enabled,
  });
  $("#sec-sync-now").disabled = !enabled;
  const pruneBtn = $("#sec-sync-prune");
  if (pruneBtn) pruneBtn.disabled = !enabled;
  const resetBtn = $("#sec-sync-reset-epoch");
  if (resetBtn) resetBtn.disabled = !enabled;

  const badge = syncEncryptionBadge(st);
  const encStatus = $("#sec-sync-enc-status");
  if (encStatus) {
    encStatus.textContent = badge.text;
    encStatus.classList.toggle("on", badge.on);
    encStatus.classList.toggle("warn", badge.warn);
  }
  const encSave = $("#sec-sync-enc-save");
  if (encSave) {
    encSave.textContent = !st?.encrypted
      ? "Enable encryption"
      : st.has_passphrase
        ? "Update passphrase"
        : "Enter passphrase";
  }
  const encDisable = $("#sec-sync-enc-disable");
  if (encDisable) encDisable.hidden = !st?.encrypted;
  const passInput = $("#sec-sync-passphrase");
  if (passInput) passInput.value = "";
  const confirmInput = $("#sec-sync-passphrase-confirm");
  if (confirmInput) confirmInput.value = "";
  renderPrunePanel(lastPrunePlan);
  updateSyncAutoGcControls();

  const meta = $("#sec-sync-meta");
  if (!st) {
    meta.textContent = "";
    return;
  }
  const pending = st.pending_ops ? ` · ${st.pending_ops} change(s) to upload` : "";
  if (st.last_synced_at) {
    const code = document.createElement("code");
    code.textContent = st.last_synced_at.slice(0, 19).replace("T", " ");
    meta.replaceChildren("Last synced: ", code, pending);
  } else {
    meta.textContent = `Not synced yet.${pending}`;
  }
}

function showSyncModalError(msg) {
  const err = $("#sec-error");
  if (err) {
    err.textContent = msg;
    err.hidden = false;
  } else {
    toast(msg);
  }
}

export async function onSaveSyncEncryption() {
  const btn = $("#sec-sync-enc-save");
  if (!btn || btn.disabled) return;
  const pass = ($("#sec-sync-passphrase")?.value || "").trim();
  const confirm = ($("#sec-sync-passphrase-confirm")?.value || "").trim();
  if (pass.length < 8) {
    showSyncModalError("Sync passphrase must be at least 8 characters");
    return;
  }
  if (pass !== confirm) {
    showSyncModalError("Sync passphrases do not match");
    return;
  }
  const err = $("#sec-error");
  if (err) err.hidden = true;
  const session = syncSession;
  const prevEpoch = lastKnownEpoch;
  btn.disabled = true;
  try {
    const nextStatus = await api.sync.enableEncryption(pass, true);
    if (session !== syncSession || state.locked) return;
    state.syncStatus = nextStatus;
    state.syncEnabled = !!state.syncStatus.enabled;
    const epochBumped =
      prevEpoch != null && state.syncStatus?.epoch != null && state.syncStatus.epoch > prevEpoch;
    if (state.syncStatus?.epoch != null) lastKnownEpoch = state.syncStatus.epoch;
    renderSyncModal();
    if (state.syncEnabled) {
      const pullRes = await pullSync({ silent: false });
      if (session !== syncSession || state.locked) return;
      await loadSyncStatus();
      if (session !== syncSession || state.locked) return;
      renderSyncModal();
      if (pullRes && !pullRes.ok) return;
      const refreshed = !!(pullRes && (pullRes.changed || pullRes.applied > 0));
      if (!refreshed) await refreshLibraryAfterSync(epochBumped);
      if (session !== syncSession || state.locked) return;
    }
    toast("Sync encryption enabled");
  } catch (e) {
    if (session === syncSession && !state.locked) showSyncModalError(e.message);
  } finally {
    btn.disabled = false;
  }
}

export async function onDisableSyncEncryption() {
  const btn = $("#sec-sync-enc-disable");
  if (!btn || btn.disabled) return;
  const session = syncSession;
  btn.disabled = true;
  try {
    const nextStatus = await api.sync.disableEncryption();
    if (session !== syncSession || state.locked) return;
    state.syncStatus = nextStatus;
    state.syncEnabled = !!state.syncStatus.enabled;
    lastUiSyncError = null;
    renderSyncModal();
    renderSyncIndicator();
    toast("Sync encryption disabled");
  } catch (e) {
    if (session === syncSession && !state.locked) showSyncModalError(e.message);
  } finally {
    btn.disabled = false;
  }
}

export async function onPreparePrunePlan() {
  const btn = $("#sec-sync-prune");
  if (!btn || btn.disabled) return;
  const err = $("#sec-error");
  if (err) err.hidden = true;
  const session = syncSession;
  const prevEpoch = lastKnownEpoch;
  btn.disabled = true;
  try {
    const plan = await api.sync.prunePlan();
    if (session !== syncSession || state.locked) return;
    await loadSyncStatus();
    if (session !== syncSession || state.locked) return;
    const epochBumped =
      prevEpoch != null && state.syncStatus?.epoch != null && state.syncStatus.epoch > prevEpoch;
    renderPrunePanel(plan);
    renderSyncModal();
    await refreshLibraryAfterSync(epochBumped);
    if (session !== syncSession || state.locked) return;
    toast("Safe prune checkpoint uploaded");
  } catch (e) {
    if (session === syncSession && !state.locked) showSyncModalError(e.message);
  } finally {
    btn.disabled = !state.syncEnabled;
  }
}

export function onResetSyncEpoch() {
  const btn = $("#sec-sync-reset-epoch");
  if (!btn || btn.disabled) return;
  openModal({
    title: "Reset sync epoch",
    description:
      "Start a fresh sync epoch from this machine's current folders? Other devices will replace their local folder structure on next sync.",
    hideInput: true,
    confirmLabel: "Reset epoch",
    destructive: true,
    onConfirm: async () => {
      const session = syncSession;
      try {
        const res = await api.sync.resetEpoch();
        if (session !== syncSession || state.locked) return true;
        await loadSyncStatus();
        if (session !== syncSession || state.locked) return true;
        clearPrunePanel();
        renderSyncModal();
        toast(`Sync epoch reset (epoch ${res.epoch})`);
        return true;
      } catch (e) {
        if (session === syncSession && !state.locked) toast(`Reset failed: ${e.message}`);
        return false;
      }
    },
  });
}

export async function onAutoCreateSyncChannel() {
  const btn = $("#sec-sync-auto-create");
  const saveBtn = $("#sec-save");
  if (!btn || btn.disabled || saveBtn?.disabled) return null;
  const err = $("#sec-error");
  if (err) err.hidden = true;
  const session = syncSession;
  const prevLabel = btn.textContent;
  const prevSaveDisabled = saveBtn ? saveBtn.disabled : false;
  btn.disabled = true;
  if (saveBtn) saveBtn.disabled = true;
  btn.textContent = "Creating…";
  try {
    const res = await api.sync.autoCreateChannel();
    if (session !== syncSession || state.locked) return null;
    const { loadDialogs, reloadChannelPrefs, highlightSidebar } = await import("/scripts/sidebar.js");
    const { refreshHomeIfOpen } = await import("/scripts/content.js");
    try {
      await loadDialogs(true);
    } catch {
      await reloadChannelPrefs({ refreshHome: false }).catch(() => {});
    }
    if (session !== syncSession || state.locked) return null;
    highlightSidebar();
    refreshHomeIfOpen();
    if (state.syncStatus) {
      state.syncStatus = { ...state.syncStatus, managed_chat_id: res.chat_id };
    } else {
      await loadSyncStatus();
    }
    if (session !== syncSession || state.locked) return null;
    renderSyncChannelOptions(res.chat_id, {
      managedChatId: res.chat_id,
      syncEnabled: !!state.syncStatus?.enabled,
    });
    updateSyncAutoGcControls();
    toast(
      res.created
        ? `Created private channel "${res.title}" — click Save to apply`
        : `Selected existing "${res.title}" channel — click Save to apply`,
    );
    return res;
  } catch (e) {
    if (session === syncSession && !state.locked) showSyncModalError(e.message);
    return null;
  } finally {
    btn.textContent = prevLabel;
    btn.disabled = false;
    if (saveBtn) saveBtn.disabled = prevSaveDisabled;
  }
}

export function bindSyncModal() {
  $("#sec-sync-now").addEventListener("click", () => {
    void syncNow({ silent: false });
  });
  $("#sec-sync-auto-create")?.addEventListener("click", onAutoCreateSyncChannel);
  $("#sec-sync-channel")?.addEventListener("change", () => {
    updateSyncAutoGcControls();
  });
  $("#sec-sync-auto-gc")?.addEventListener("change", (ev) => {
    autoGcPref = !!ev.target.checked;
    updateSyncAutoGcControls();
  });
  $("#sec-sync-prune")?.addEventListener("click", onPreparePrunePlan);
  $("#sec-sync-enc-save")?.addEventListener("click", onSaveSyncEncryption);
  $("#sec-sync-enc-disable")?.addEventListener("click", onDisableSyncEncryption);
  $("#sec-sync-reset-epoch")?.addEventListener("click", onResetSyncEpoch);
}

// Persist the enable toggle + device name + target channel + Auto-GC; returns
// true on success. When sync ends up enabled, immediately pull so saving alone
// restores the structure from the target chat — no separate "Sync now" needed.
export async function saveSyncSettings() {
  const session = syncSession;
  const prevEnabled = state.syncEnabled;
  const prevChatId = state.syncStatus?.chat_id ?? null;
  const prevManagedChatId = state.syncStatus?.managed_chat_id ?? null;
  const prevEpoch = lastKnownEpoch;
  const enabled = $("#sec-sync-enabled").checked;
  const deviceName = $("#sec-sync-device").value.trim();
  const raw = $("#sec-sync-channel").value;
  const isAuto = raw === AUTO_SYNC_CHANNEL_VALUE;
  const warnRaw = $("#sec-sync-warn").value;
  const warnThreshold = warnRaw === "" ? null : Math.max(0, Math.trunc(Number(warnRaw)) || 0);
  const autoGcEl = $("#sec-sync-auto-gc");
  const autoGc = autoGcEl && !autoGcEl.disabled ? !!autoGcEl.checked : !!autoGcPref;
  const payload = {
    enabled,
    device_name: deviceName,
    warn_threshold: warnThreshold,
    auto_gc: autoGc,
    auto_create_channel: isAuto && enabled,
  };
  if (!isAuto) {
    payload.chat_id = raw ? Number(raw) : 0; // 0 = Saved Messages
  }
  const autoCreateBtn = $("#sec-sync-auto-create");
  const prevAutoCreateDisabled = autoCreateBtn ? autoCreateBtn.disabled : false;
  if (autoCreateBtn) autoCreateBtn.disabled = true;
  try {
    const status = await api.sync.setSettings(payload);
    if (session !== syncSession || state.locked) return false;
    state.syncStatus = status;
    state.syncEnabled = !!status.enabled;
    if (!state.syncEnabled) lastUiSyncError = null;
    if ((status.chat_id ?? null) !== prevChatId) clearPrunePanel();
    renderSyncIndicator();
    const needsDialogReload =
      status.enabled &&
      status.chat_id != null &&
      (!state.dialogs.some((d) => d && d.chat_id === status.chat_id) ||
        (isAuto &&
          (status.managed_chat_id !== prevManagedChatId ||
            !state.hiddenChannels.has(status.chat_id))));
    if (state.syncEnabled && status.encrypted && !status.has_passphrase) {
      const epochReplaced =
        prevEpoch != null && status.epoch != null && status.epoch > prevEpoch;
      if (status.epoch != null) lastKnownEpoch = status.epoch;
      if (needsDialogReload) {
        await refreshLibraryAfterSync(epochReplaced, { reloadDialogs: true });
        if (session !== syncSession || state.locked) return false;
      }
      renderSyncModal();
      showSyncModalError("Sync channel is encrypted — enter your sync passphrase below.");
      return false;
    }
    if (state.syncEnabled) {
      const pullRes = await pullSync({ silent: false, reloadDialogs: needsDialogReload });
      if (session !== syncSession || state.locked) return false;
      await loadSyncStatus();
      if (session !== syncSession || state.locked) return false;
      const finalEpoch = state.syncStatus?.epoch ?? status.epoch;
      const epochReplaced = prevEpoch != null && finalEpoch != null && finalEpoch > prevEpoch;
      if (finalEpoch != null) lastKnownEpoch = finalEpoch;
      const refreshed = !!(pullRes && (pullRes.changed || pullRes.applied > 0));
      const targetChanged = !prevEnabled || (state.syncStatus?.chat_id ?? null) !== prevChatId;
      if (!refreshed && (targetChanged || needsDialogReload || epochReplaced)) {
        await refreshLibraryAfterSync(epochReplaced, { reloadDialogs: needsDialogReload });
      }
    }
    return true;
  } finally {
    if (autoCreateBtn) autoCreateBtn.disabled = prevAutoCreateDisabled;
  }
}
