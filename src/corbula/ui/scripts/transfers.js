import { api } from "/scripts/api.js";
import { $, state, toast, humanSize } from "/scripts/core.js";
import { closeAllPopovers } from "/scripts/navigation.js";

/* -------- Persistent transfer queue (downloads + GUI/Mount uploads) -------- */
const ACTIVE_STATUSES = new Set(["queued", "running"]);
const POLL_MS = 600;
const MAX_POLL_ERRORS = 5;

let transferItems = [];
let activeCount = 0;
let mountUploadsActive = 0;
let pollTimer = null;
let pollErrors = 0;
let refreshInFlight = false;
let refreshQueued = false;
let transferSession = 0;
const localUploadControllers = new Map();

export function formatSpeed(bps) {
  if (!Number.isFinite(bps) || bps <= 0) return "";
  return `${humanSize(bps)}/s`;
}

export function formatTransferMeta(item) {
  const status = item.status || "";
  if (status === "queued") {
    return item.total > 0 ? `Queued · ${humanSize(item.total)}` : "Queued";
  }
  if (status === "running") {
    const parts = [];
    if (item.total > 0) {
      const pct = Math.min(100, Math.round((item.transferred / item.total) * 100));
      parts.push(`${pct}%`);
      parts.push(`${humanSize(item.transferred)} / ${humanSize(item.total)}`);
    } else if (item.transferred > 0) {
      parts.push(humanSize(item.transferred));
    } else {
      parts.push("Starting…");
    }
    const speed = formatSpeed(item.speed_bps);
    if (speed) parts.push(speed);
    return parts.join(" · ");
  }
  if (status === "done") {
    const size = item.total || item.transferred;
    return size > 0 ? `Done · ${humanSize(size)}` : "Done";
  }
  if (status === "cancelled") return "Canceled";
  if (status === "error") return item.error ? `Error: ${item.error}` : "Failed";
  return status;
}

export function summarizeTransfers(items, active) {
  if (active > 0) {
    let totalSpeed = 0;
    let hasDown = false;
    let hasUp = false;
    for (const item of items) {
      if (!ACTIVE_STATUSES.has(item.status)) continue;
      if (item.direction === "download") hasDown = true;
      else if (item.direction === "upload") hasUp = true;
      if (Number.isFinite(item.speed_bps) && item.speed_bps > 0) {
        totalSpeed += item.speed_bps;
      }
    }
    const arrow = hasDown && hasUp ? "⇅" : hasUp ? "↑" : "↓";
    const speed = formatSpeed(totalSpeed);
    return {
      active: true,
      label: speed ? `${arrow} ${active} active · ${speed}` : `${arrow} ${active} active`,
    };
  }
  if (items.length > 0) {
    return { active: false, label: `Transfers (${items.length})` };
  }
  return { active: false, label: "Transfers" };
}

export function registerUploadController(token, controller) {
  if (token && controller) localUploadControllers.set(token, controller);
}

export function unregisterUploadController(token) {
  if (token) localUploadControllers.delete(token);
}

export function getMountUploadsActive() {
  return mountUploadsActive;
}

export function stopTransferPolling() {
  transferSession++;
  refreshQueued = false;
  pollErrors = 0;
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  const pop = $("#transfers-pop");
  if (pop) pop.hidden = true;
  const btn = $("#transfers-btn");
  if (btn) btn.setAttribute("aria-expanded", "false");
}

export function resetTransfers() {
  stopTransferPolling();
  for (const controller of localUploadControllers.values()) {
    try { controller.abort(); } catch { /* ignore */ }
  }
  localUploadControllers.clear();
  transferItems = [];
  activeCount = 0;
  mountUploadsActive = 0;
  renderTransfersUI();
}

function scheduleNextPoll(session) {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (
    session !== transferSession ||
    state.locked ||
    (activeCount <= 0 && localUploadControllers.size === 0)
  ) {
    return;
  }
  pollTimer = setTimeout(() => {
    pollTimer = null;
    if (session !== transferSession || state.locked) return;
    void refreshTransfers({ silent: true });
  }, POLL_MS);
}

export function notifyTransferActivity() {
  if (state.locked) return;
  void refreshTransfers({ silent: true });
}

export async function refreshTransfers({ silent = true } = {}) {
  if (state.locked) return null;
  if (refreshInFlight) {
    refreshQueued = true;
    return null;
  }
  refreshInFlight = true;
  refreshQueued = false;
  const session = transferSession;
  try {
    const data = await api.transfers.list();
    if (session !== transferSession || state.locked || !data) return null;
    pollErrors = 0;
    transferItems = Array.isArray(data.items) ? data.items : [];
    activeCount = Number(data.active_count) || 0;
    mountUploadsActive = Number(data.mount_uploads_active) || 0;
    renderTransfersUI();
    scheduleNextPoll(session);
    return data;
  } catch (e) {
    if (!silent) toast(`Failed to load transfers: ${e.message}`);
    pollErrors++;
    if (pollErrors < MAX_POLL_ERRORS) scheduleNextPoll(session);
    return null;
  } finally {
    refreshInFlight = false;
    if (refreshQueued && session === transferSession && !state.locked) {
      refreshQueued = false;
      void refreshTransfers({ silent: true });
    }
  }
}

function renderTransfersUI() {
  const btn = $("#transfers-btn");
  const label = $("#transfers-label");
  const clearBtn = $("#transfers-clear");
  const list = $("#transfers-list");
  if (!btn || !label || !list) return;

  const summary = summarizeTransfers(transferItems, activeCount);
  label.textContent = summary.label;
  btn.classList.toggle("active", summary.active);

  const hasFinished = transferItems.some((item) => !ACTIVE_STATUSES.has(item.status));
  if (clearBtn) clearBtn.hidden = !hasFinished;

  if (!transferItems.length) {
    const empty = document.createElement("p");
    empty.className = "transfers-empty";
    empty.textContent = "No recent transfers";
    list.replaceChildren(empty);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const item of transferItems) {
    frag.appendChild(buildTransferRow(item));
  }
  list.replaceChildren(frag);
}

function buildTransferRow(item) {
  const isActive = ACTIVE_STATUSES.has(item.status);
  const row = document.createElement("div");
  row.className = "transfer-row";
  if (isActive) row.classList.add("is-active");
  if (item.status === "error") row.classList.add("is-error");

  const head = document.createElement("div");
  head.className = "transfer-row-head";

  const dir = document.createElement("span");
  dir.className = "transfer-dir";
  dir.setAttribute("aria-hidden", "true");
  dir.textContent = item.direction === "upload" ? "⬆" : "⬇";

  const name = document.createElement("span");
  name.className = "transfer-name";
  name.textContent = item.name || "(unnamed)";
  name.title = item.dest_path || item.name || "";

  head.append(dir, name);

  if (item.source === "mount") {
    const badge = document.createElement("span");
    badge.className = "transfer-badge";
    badge.textContent = "Mount";
    head.appendChild(badge);
  }

  const actions = document.createElement("div");
  actions.className = "transfer-actions";

  if (isActive) {
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "transfer-act destructive";
    cancelBtn.textContent = "Cancel";
    cancelBtn.addEventListener("click", async () => {
      cancelBtn.disabled = true;
      await cancelTransfer(item);
    });
    actions.appendChild(cancelBtn);
  } else {
    if (item.direction === "download" && item.status === "done") {
      const revealBtn = document.createElement("button");
      revealBtn.type = "button";
      revealBtn.className = "transfer-act";
      revealBtn.textContent = "Show";
      revealBtn.title = "Show in folder";
      revealBtn.addEventListener("click", async () => {
        try { await api.downloads.reveal(item.id); }
        catch (e) { toast(`Reveal failed: ${e.message}`); }
      });
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "transfer-act";
      openBtn.textContent = "Open";
      openBtn.addEventListener("click", async () => {
        try { await api.downloads.open(item.id); }
        catch (e) { toast(`Open failed: ${e.message}`); }
      });
      actions.append(revealBtn, openBtn);
    } else if (item.direction === "upload" && item.status === "done" && item.folder_id != null) {
      const openFolderBtn = document.createElement("button");
      openFolderBtn.type = "button";
      openFolderBtn.className = "transfer-act";
      openFolderBtn.textContent = "Folder";
      openFolderBtn.title = "Open destination folder";
      openFolderBtn.addEventListener("click", async () => {
        const folder = state.folders.find((f) => f.id === item.folder_id);
        if (!folder) {
          toast("Folder no longer exists");
          return;
        }
        closeAllPopovers();
        const { navigate } = await import("/scripts/navigation.js");
        navigate({ kind: "folder", id: folder.id, title: folder.name });
      });
      actions.appendChild(openFolderBtn);
    }

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "transfer-act transfer-dismiss";
    removeBtn.setAttribute("aria-label", "Remove");
    removeBtn.title = "Remove from list";
    removeBtn.textContent = "✕";
    removeBtn.addEventListener("click", async () => {
      removeBtn.disabled = true;
      await removeTransfer(item);
    });
    actions.appendChild(removeBtn);
  }

  head.appendChild(actions);
  row.appendChild(head);

  if (isActive) {
    const progress = document.createElement("progress");
    progress.className = "transfer-progress";
    if (item.total > 0) {
      progress.max = item.total;
      progress.value = Math.min(item.transferred, item.total);
    }
    row.appendChild(progress);
  }

  const meta = document.createElement("div");
  meta.className = "transfer-meta";
  meta.textContent = formatTransferMeta(item);
  row.appendChild(meta);

  return row;
}

async function cancelTransfer(item) {
  try {
    if (item.direction === "upload") {
      const controller = localUploadControllers.get(item.id);
      if (controller) controller.abort();
      await api.transfers.cancelUpload(item.id);
    } else {
      await api.downloads.cancel(item.id);
    }
  } catch (e) {
    if (e.status !== 404) toast(`Cancel failed: ${e.message}`);
  }
  await refreshTransfers({ silent: true });
}

async function removeTransfer(item) {
  try {
    if (item.direction === "upload") {
      await api.transfers.removeUpload(item.id);
    } else {
      await api.downloads.remove(item.id);
    }
  } catch (e) {
    if (e.status !== 404) toast(`Remove failed: ${e.message}`);
  }
  await refreshTransfers({ silent: true });
}

export function bindTransfers() {
  const btn = $("#transfers-btn");
  const pop = $("#transfers-pop");
  const clearBtn = $("#transfers-clear");
  if (!btn || !pop) return;

  btn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    const wasOpen = !pop.hidden;
    closeAllPopovers();
    if (!wasOpen) {
      pop.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      void refreshTransfers({ silent: false });
    }
  });
  pop.addEventListener("click", (ev) => ev.stopPropagation());

  if (clearBtn) {
    clearBtn.addEventListener("click", async () => {
      if (clearBtn.disabled) return;
      clearBtn.disabled = true;
      try {
        await api.transfers.clearFinished();
        await refreshTransfers({ silent: true });
      } catch (e) {
        toast(`Clear failed: ${e.message}`);
      } finally {
        clearBtn.disabled = false;
      }
    });
  }
  renderTransfersUI();
}
