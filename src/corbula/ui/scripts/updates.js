import { api } from "/scripts/api.js";
import {
  $,
  state,
  toast,
  humanSize,
  readStorage,
  writeStorage,
} from "/scripts/core.js";
import { getMountUploadsActive } from "/scripts/transfers.js";

/* -------- GitHub Release update notifications & confirmed in-app install -------- */
export const DISMISSED_UPDATE_KEY = "tn:dismissed-update";
const POLL_MS = 350;
const MAX_POLL_ERRORS = 5;

let updateSession = 0;
let checkSeq = 0;
let lastStatus = null;
let updateToastEl = null;
let pollTimer = null;
let pollErrors = 0;
let restartTimer = null;
let installInFlight = false;
let liveMountUploadsCount = null;
let restarting = false;

function currentMountUploadsActive() {
  return liveMountUploadsCount !== null ? liveMountUploadsCount : getMountUploadsActive();
}

async function fetchLiveMountUploads() {
  try {
    const data = await api.transfers.list();
    if (data && typeof data === "object" && "mount_uploads_active" in data) {
      liveMountUploadsCount = Number(data.mount_uploads_active) || 0;
      return liveMountUploadsCount;
    }
  } catch {
    /* fall back to cached transfer count */
  }
  return currentMountUploadsActive();
}

export function isUpdateRestarting() {
  return restarting;
}

export function getLastUpdateStatus() {
  return lastStatus;
}

export function formatUpdateProgress(status) {
  if (!status) return "";
  if (status.state === "downloading") {
    const done = Number(status.downloaded_bytes) || 0;
    const total = Number(status.total_bytes) || 0;
    if (total > 0) {
      const pct = Math.min(100, Math.round((done / total) * 100));
      return `Downloading… ${pct}% · ${humanSize(done)} / ${humanSize(total)}`;
    }
    return done > 0 ? `Downloading… ${humanSize(done)}` : "Starting download…";
  }
  if (status.state === "verifying") return "Verifying SHA-256 checksum…";
  if (status.state === "ready_to_restart") {
    return "Verified. Closing Corbula to install and restart…";
  }
  return "";
}

function removeUpdateToast() {
  if (updateToastEl) {
    updateToastEl.remove();
    updateToastEl = null;
  }
}

function stopUpdatePolling() {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  pollErrors = 0;
}

function cancelRestartTimer() {
  if (restartTimer !== null) {
    clearTimeout(restartTimer);
    restartTimer = null;
  }
}

export function syncAboutUpdateStatus(status = lastStatus) {
  const el = $("#about-update-status");
  if (!el) return;
  if (!status) {
    el.hidden = true;
    el.textContent = "";
    el.classList.remove("available");
    return;
  }
  el.hidden = false;
  if (status.update_available && status.latest_version) {
    el.classList.add("available");
    el.textContent = status.can_auto_update
      ? `Update v${status.latest_version} available (ready to install)`
      : `Update v${status.latest_version} available on GitHub`;
  } else if (status.state === "up_to_date") {
    el.classList.remove("available");
    el.textContent = `Up to date (v${status.current_version})`;
  } else if (status.state === "error" && status.error) {
    el.classList.remove("available");
    el.textContent = status.error;
  } else {
    el.hidden = true;
    el.textContent = "";
    el.classList.remove("available");
  }
}

async function openReleaseLink() {
  try {
    const res = await api.updates.openRelease();
    if (res && res.opened === false) {
      toast(`Could not open browser. Visit: ${res.url || "GitHub Releases"}`);
    }
  } catch (e) {
    toast(`Could not open release page: ${e.message}`);
  }
}

export function showUpdateToast(status, { ignoreDismissed = false } = {}) {
  if (!status || !status.update_available || !status.latest_version) return null;
  if (!ignoreDismissed && readStorage(DISMISSED_UPDATE_KEY) === status.latest_version) {
    return null;
  }
  const host = $("#toasts");
  if (!host) return null;
  removeUpdateToast();

  const t = document.createElement("div");
  t.className = "toast toast-update";
  t.dataset.updateVersion = status.latest_version;

  const head = document.createElement("div");
  head.className = "toast-head";
  const label = document.createElement("div");
  label.className = "toast-label";
  label.textContent = `Corbula v${status.latest_version} available`;
  const close = document.createElement("button");
  close.className = "toast-close";
  close.type = "button";
  close.setAttribute("aria-label", "Dismiss update notification");
  close.textContent = "✕";
  close.addEventListener("click", () => {
    writeStorage(DISMISSED_UPDATE_KEY, status.latest_version);
    removeUpdateToast();
  });
  head.append(label, close);

  const sub = document.createElement("div");
  sub.className = "toast-sub";
  sub.textContent = status.can_auto_update
    ? "New release ready to install in-app."
    : status.can_auto_update_reason || "Portable build — download from GitHub.";

  const actions = document.createElement("div");
  actions.className = "toast-actions";

  if (status.can_auto_update) {
    const installBtn = document.createElement("button");
    installBtn.type = "button";
    installBtn.className = "toast-action toast-action-primary";
    installBtn.textContent = "Update…";
    installBtn.addEventListener("click", () => {
      removeUpdateToast();
      openUpdateModal(status);
    });
    const relBtn = document.createElement("button");
    relBtn.type = "button";
    relBtn.className = "toast-action";
    relBtn.textContent = "Release";
    relBtn.addEventListener("click", () => void openReleaseLink());
    actions.append(installBtn, relBtn);
  } else {
    const relBtn = document.createElement("button");
    relBtn.type = "button";
    relBtn.className = "toast-action toast-action-primary";
    relBtn.textContent = "Open Release";
    relBtn.addEventListener("click", () => void openReleaseLink());
    actions.appendChild(relBtn);
  }

  t.append(head, sub, actions);
  host.appendChild(t);
  updateToastEl = t;
  return t;
}

function renderUpdateModal(status) {
  if (!status) return;
  const verEl = $("#update-versions");
  if (verEl) {
    verEl.textContent = status.latest_version
      ? `v${status.current_version} → v${status.latest_version}`
      : `v${status.current_version}`;
  }
  const summaryEl = $("#update-summary");
  if (summaryEl) {
    if (status.can_auto_update) {
      const parts = [];
      if (status.asset_name) parts.push(status.asset_name);
      if (status.asset_size) parts.push(humanSize(status.asset_size));
      parts.push("SHA-256 verified before install");
      summaryEl.textContent = parts.join(" · ");
    } else {
      summaryEl.textContent =
        status.can_auto_update_reason || "Portable build — download the new release from GitHub.";
    }
  }

  const activeMountUploads = currentMountUploadsActive();
  const warnEl = $("#update-warning");
  if (warnEl) {
    if (status.can_auto_update && activeMountUploads > 0) {
      warnEl.textContent = `${activeMountUploads} mounted-drive upload${activeMountUploads === 1 ? "" : "s"} still in progress. Finish or cancel uploads before updating.`;
      warnEl.hidden = false;
    } else if (status.can_auto_update && state.mount?.mounted) {
      warnEl.textContent =
        "Your mounted drive will be safely unmounted before installing, and Corbula will restart automatically.";
      warnEl.hidden = false;
    } else if (status.can_auto_update) {
      warnEl.textContent =
        "Corbula will close cleanly to apply the update and restart automatically.";
      warnEl.hidden = false;
    } else {
      warnEl.hidden = true;
      warnEl.textContent = "";
    }
  }

  const notesEl = $("#update-notes");
  if (notesEl) {
    const notes = String(status.release_notes || "").trim();
    notesEl.hidden = !notes;
    notesEl.textContent = notes;
  }

  const inProgress =
    status.state === "downloading" ||
    status.state === "verifying" ||
    status.state === "ready_to_restart";
  const progWrap = $("#update-progress-wrap");
  const progEl = $("#update-progress");
  const progMeta = $("#update-progress-meta");
  if (progWrap) progWrap.hidden = !inProgress;
  if (progEl && inProgress) {
    if (status.state === "downloading" && status.total_bytes > 0) {
      progEl.max = 100;
      progEl.value = Math.min(100, Math.round((status.downloaded_bytes / status.total_bytes) * 100));
    } else if (status.state === "ready_to_restart") {
      progEl.max = 100;
      progEl.value = 100;
    } else {
      progEl.removeAttribute("value");
    }
  }
  if (progMeta) progMeta.textContent = formatUpdateProgress(status);

  const errEl = $("#update-error");
  if (errEl) {
    const hasErr = status.state === "error" && !!status.error;
    errEl.hidden = !hasErr;
    errEl.textContent = hasErr ? status.error : "";
  }

  const installBtn = $("#update-install");
  if (installBtn) {
    installBtn.hidden = !status.can_auto_update;
    installBtn.disabled =
      inProgress ||
      installInFlight ||
      !status.can_auto_update ||
      activeMountUploads > 0 ||
      restarting;
    installBtn.textContent =
      status.state === "ready_to_restart"
        ? "Restarting…"
        : inProgress || installInFlight
          ? "Updating…"
          : "Download & Install";
  }

  const cancelBtn = $("#update-cancel");
  if (cancelBtn) {
    cancelBtn.disabled = restarting || status.state === "ready_to_restart";
    cancelBtn.textContent = status.state === "downloading" ? "Cancel download" : "Cancel";
  }
}

export function openUpdateModal(status = lastStatus) {
  if (state.locked || !status) return;
  const session = updateSession;
  liveMountUploadsCount = null;
  lastStatus = status;
  renderUpdateModal(status);
  const root = $("#update-modal");
  if (!root) return;
  root.hidden = false;
  if (status.state === "downloading" || status.state === "verifying") {
    scheduleInstallPoll(session);
  } else if (status.state === "ready_to_restart") {
    triggerGracefulRestart();
  }
  void fetchLiveMountUploads().then(() => {
    if (session === updateSession && !state.locked && !root.hidden && lastStatus) {
      renderUpdateModal(lastStatus);
    }
  });
  setTimeout(() => {
    if (session === updateSession && !state.locked && !root.hidden) {
      const target =
        status.can_auto_update && !$("#update-install")?.disabled
          ? $("#update-install")
          : $("#update-open-release");
      target?.focus?.();
    }
  }, 0);
}

export function closeUpdateModal({ cancelActive = false } = {}) {
  if (restarting) return;
  stopUpdatePolling();
  cancelRestartTimer();
  const root = $("#update-modal");
  if (root) root.hidden = true;
  const shouldCancel =
    cancelActive &&
    (installInFlight ||
      (lastStatus &&
        (lastStatus.state === "downloading" ||
          lastStatus.state === "verifying" ||
          lastStatus.state === "ready_to_restart")));
  if (shouldCancel) {
    const cancelSession = ++updateSession;
    installInFlight = false;
    void api.updates.cancel().then((st) => {
      if (cancelSession === updateSession && !state.locked && st) {
        lastStatus = st;
        syncAboutUpdateStatus(st);
      }
    }).catch(() => {});
  }
}

export function resetUpdateUi({ clearStatus = false } = {}) {
  updateSession++;
  restarting = false;
  installInFlight = false;
  liveMountUploadsCount = null;
  stopUpdatePolling();
  cancelRestartTimer();
  removeUpdateToast();
  if (clearStatus) {
    lastStatus = null;
    syncAboutUpdateStatus(null);
  }
  const root = $("#update-modal");
  if (root) root.hidden = true;
}

function triggerGracefulRestart() {
  if (restarting || state.locked) return;
  restarting = true;
  const session = updateSession;
  if (lastStatus) renderUpdateModal(lastStatus);
  const quitFn = window.pywebview?.api?.quit;
  if (typeof quitFn === "function") {
    cancelRestartTimer();
    restartTimer = setTimeout(() => {
      restartTimer = null;
      if (session !== updateSession || state.locked || !restarting) return;
      try {
        quitFn();
      } catch {
        restarting = false;
        if (lastStatus) renderUpdateModal(lastStatus);
      }
    }, 150);
  } else {
    restarting = false;
    const progMeta = $("#update-progress-meta");
    if (progMeta) {
      progMeta.textContent = "Installer verified and staged. Quit Corbula to finish updating.";
    }
    const cancelBtn = $("#update-cancel");
    if (cancelBtn) cancelBtn.disabled = false;
  }
}

function scheduleInstallPoll(session) {
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  if (session !== updateSession || state.locked) return;
  pollTimer = setTimeout(async () => {
    pollTimer = null;
    if (session !== updateSession || state.locked) return;
    let st;
    try {
      st = await api.updates.status();
    } catch {
      if (session !== updateSession || state.locked) return;
      pollErrors++;
      if (pollErrors < MAX_POLL_ERRORS) {
        scheduleInstallPoll(session);
      } else if (lastStatus) {
        lastStatus = {
          ...lastStatus,
          state: "error",
          error: "Lost connection while checking update status.",
        };
        renderUpdateModal(lastStatus);
      }
      return;
    }
    if (session !== updateSession || state.locked || !st) return;
    pollErrors = 0;
    lastStatus = st;
    renderUpdateModal(st);
    syncAboutUpdateStatus(st);
    if (st.state === "downloading" || st.state === "verifying") {
      scheduleInstallPoll(session);
    } else if (st.state === "ready_to_restart") {
      const activeUploads = await fetchLiveMountUploads();
      if (session !== updateSession || state.locked) return;
      if (activeUploads > 0) {
        renderUpdateModal(st);
        const progMeta = $("#update-progress-meta");
        if (progMeta) {
          progMeta.textContent =
            "Update verified. Finish or cancel mounted-drive uploads, then quit Corbula to finish updating.";
        }
        const cancelBtn = $("#update-cancel");
        if (cancelBtn) cancelBtn.disabled = false;
        return;
      }
      triggerGracefulRestart();
    }
  }, POLL_MS);
}

export async function confirmAndInstallUpdate() {
  if (state.locked || restarting || installInFlight) return null;
  const session = updateSession;
  installInFlight = true;
  if (lastStatus) renderUpdateModal(lastStatus);
  try {
    const activeUploads = await fetchLiveMountUploads();
    if (session !== updateSession || state.locked) return null;
    if (activeUploads > 0) {
      if (lastStatus) renderUpdateModal(lastStatus);
      return null;
    }
    const st = await api.updates.install();
    if (session !== updateSession || state.locked || !st) return null;
    lastStatus = st;
    renderUpdateModal(st);
    if (st.state === "ready_to_restart") {
      triggerGracefulRestart();
    } else if (st.state === "downloading" || st.state === "verifying") {
      pollErrors = 0;
      scheduleInstallPoll(session);
    }
    return st;
  } catch (e) {
    if (session !== updateSession || state.locked) return null;
    if (lastStatus) {
      lastStatus = { ...lastStatus, state: "error", error: e.message || String(e) };
      renderUpdateModal(lastStatus);
    }
    return null;
  } finally {
    installInFlight = false;
    if (session === updateSession && !state.locked && lastStatus) {
      renderUpdateModal(lastStatus);
    }
  }
}

export async function checkForUpdates({ manual = false, force = false } = {}) {
  if (state.locked) return null;
  const session = updateSession;
  const seq = ++checkSeq;
  const aboutBtn = $("#about-update-btn");
  const aboutStatus = $("#about-update-status");
  if (manual) {
    if (aboutBtn) aboutBtn.disabled = true;
    if (aboutStatus) {
      aboutStatus.hidden = false;
      aboutStatus.classList.remove("available");
      aboutStatus.textContent = "Checking for updates…";
    }
  }
  try {
    const st = await api.updates.check(force);
    if (session !== updateSession || seq !== checkSeq || state.locked || !st) return null;
    lastStatus = st;
    syncAboutUpdateStatus(st);
    if (st.update_available) {
      if (manual) {
        const aboutModal = $("#about-modal");
        if (aboutModal) aboutModal.hidden = true;
        if (st.can_auto_update) openUpdateModal(st);
        else showUpdateToast(st, { ignoreDismissed: true });
      } else {
        showUpdateToast(st);
      }
    } else if (manual) {
      if (st.state === "error" && st.error) toast(st.error);
      else toast(`Corbula v${st.current_version} is up to date`);
    }
    return st;
  } catch (e) {
    if (manual && session === updateSession && seq === checkSeq && !state.locked) {
      toast(`Update check failed: ${e.message}`);
    }
    return null;
  } finally {
    if (manual && aboutBtn) aboutBtn.disabled = false;
  }
}

export function bindUpdates() {
  $("#about-update-btn")?.addEventListener("click", () => {
    void checkForUpdates({ manual: true, force: true });
  });

  const root = $("#update-modal");
  if (!root) return;
  root.addEventListener("click", (ev) => {
    if (ev.target.matches("[data-update-dismiss]")) {
      closeUpdateModal({ cancelActive: true });
    }
  });
  $("#update-open-release")?.addEventListener("click", () => {
    void openReleaseLink();
  });
  $("#update-install")?.addEventListener("click", () => {
    void confirmAndInstallUpdate();
  });
}
