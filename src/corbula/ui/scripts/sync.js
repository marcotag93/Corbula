import { api } from "/scripts/api.js";
import { $, state, toast, escapeHTML } from "/scripts/core.js";

/* -------- Cross-machine folder sync -------- */
// The structure WAL lives in Telegram Saved Messages. We pull (and merge) on
// login/unlock and push local changes on a short debounce. All best-effort: a
// transient failure never blocks the UI, it just retries on the next trigger.

const PUSH_DEBOUNCE_MS = 2500;
let pushTimer = null;

// Queue a push of pending local ops after edits settle. No-op when sync is off.
export function schedulePush() {
  if (!state.syncEnabled) return;
  if (pushTimer) clearTimeout(pushTimer);
  pushTimer = setTimeout(() => {
    pushTimer = null;
    void pushNow();
  }, PUSH_DEBOUNCE_MS);
}

async function pushNow() {
  try {
    await api.sync.push();
  } catch {
    /* best-effort; retried on the next change */
  }
}

// Pull remote segments, merge them, and refresh the UI if anything changed.
export async function pullSync({ silent = true } = {}) {
  if (!state.syncEnabled) return;
  let res;
  try {
    res = await api.sync.pull();
  } catch {
    return;
  }
  if (!res || !res.ok || res.applied <= 0) return;
  // Imported lazily to avoid an import cycle (history → sync → sidebar → history).
  const { loadFolders } = await import("/scripts/sidebar.js");
  const { renderView, refreshHomeIfOpen } = await import("/scripts/content.js");
  await loadFolders();
  if (state.view && state.view.kind === "folder") await renderView();
  refreshHomeIfOpen();
  if (!silent) toast(`Synced ${res.applied} change${res.applied === 1 ? "" : "s"}`);
}

// Remind the user to prune the append-only WAL when the sync chat holds more
// than the threshold. Fires on every login / unlock (no once-per-session latch)
// and is best-effort: a transient failure stays silent.
export async function maybeWarnSyncSegments() {
  let info;
  try {
    info = await api.sync.segmentCount();
  } catch {
    return;
  }
  if (!info || !info.over) return;
  toast(
    `⚠️ More than ${info.threshold} folder-sync files in your Telegram channel. ` +
      `Delete the old ".corbula-sync-*.json" messages to keep folder sync fast.`,
  );
}

// Load sync status into state (called on login and when opening Settings).
export async function loadSyncStatus() {
  try {
    state.syncStatus = await api.sync.status();
    state.syncEnabled = !!state.syncStatus.enabled;
  } catch {
    state.syncStatus = null;
    state.syncEnabled = false;
  }
}

// On a signed-in launch / unlock: learn whether sync is on, then pull.
export async function initSync() {
  await loadSyncStatus();
  await pullSync();
}

/* -------- Settings modal integration -------- */

// Fill the target-channel <select> with Saved Messages + the owned channels,
// selecting the configured one. Saved Messages is the empty-value default.
function renderSyncChannelOptions(currentChatId) {
  const sel = $("#sec-sync-channel");
  const opts = ['<option value="">Saved Messages</option>'];
  const seen = new Set();
  const add = (chatId, title) => {
    if (chatId == null || seen.has(String(chatId))) return;
    seen.add(String(chatId));
    opts.push(`<option value="${chatId}">${escapeHTML(title)}</option>`);
  };
  if (state.savedMessages) add(state.savedMessages.chat_id, state.savedMessages.title);
  for (const d of state.dialogs || []) add(d.chat_id, d.title);
  sel.innerHTML = opts.join("");
  sel.value = currentChatId == null ? "" : String(currentChatId);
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
  renderSyncChannelOptions(st ? st.chat_id : null);
  $("#sec-sync-now").disabled = !enabled;
  const meta = $("#sec-sync-meta");
  if (!st) {
    meta.textContent = "";
    return;
  }
  const when = st.last_synced_at
    ? `Last synced: <code>${escapeHTML(st.last_synced_at.slice(0, 19).replace("T", " "))}</code>`
    : "Not synced yet.";
  const pending = st.pending_ops ? ` · ${st.pending_ops} change(s) to upload` : "";
  meta.innerHTML = `${when}${pending}`;
}

export function bindSyncModal() {
  $("#sec-sync-now").addEventListener("click", async () => {
    const btn = $("#sec-sync-now");
    btn.disabled = true;
    try {
      await pushNow();
      await pullSync({ silent: false });
      await loadSyncStatus();
      renderSyncModal();
    } finally {
      btn.disabled = !state.syncEnabled;
    }
  });
}

// Persist the enable toggle + device name + target channel; returns false on failure.
// When sync ends up enabled, immediately pull so saving alone restores the
// structure from the target chat — no separate "Sync now" click needed.
export async function saveSyncSettings() {
  const enabled = $("#sec-sync-enabled").checked;
  const deviceName = $("#sec-sync-device").value.trim();
  const raw = $("#sec-sync-channel").value;
  const chatId = raw ? Number(raw) : 0; // 0 = Saved Messages
  const warnRaw = $("#sec-sync-warn").value;
  const warnThreshold = warnRaw === "" ? null : Math.max(0, Number(warnRaw) || 0);
  const status = await api.sync.setSettings({
    enabled,
    device_name: deviceName,
    chat_id: chatId,
    warn_threshold: warnThreshold,
  });
  state.syncStatus = status;
  state.syncEnabled = !!status.enabled;
  if (state.syncEnabled) {
    await pullSync({ silent: false });
    await loadSyncStatus();
  }
  return true;
}
