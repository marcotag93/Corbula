import { api } from "/scripts/api.js";
import { $, state, toast, hasAnySelection } from "/scripts/core.js";
import {
  currentRenderSeq, isFolderOpBusy, isSearchView, itemsSignature, missingSignature,
  refreshSearchIfOpen, renderItems, setFolderMissing,
} from "/scripts/content.js";
import { foldersSignature, loadFolders } from "/scripts/sidebar.js";
import { renderPathbar } from "/scripts/navigation.js";
import { openModal } from "/scripts/modal.js";
import { notifyTransferActivity, refreshTransfers } from "/scripts/transfers.js";

/* -------- Mount as drive (WinFsp / FUSE) -------- */
const AUTO_REFRESH_MS = 3000;
let autoRefreshPending = false;
let lastRevision = null;
let autoMountSession = 0;
let autoMountAttempted = false;
let autoMountInFlight = false;
let autoMountActiveSession = -1;
let autoMountTail = Promise.resolve();

export function isAutoMountInFlight() {
  return autoMountInFlight;
}

export function resetAutoMountSession() {
  autoMountSession++;
  autoMountAttempted = false;
}

export async function loadAutoMount() {
  try {
    const res = await api.settings.getAutoMount();
    state.autoMount = !!res?.enabled;
  } catch {
    state.autoMount = false;
  }
  return state.autoMount;
}

export async function maybeAutoMount({ force = false, waitFor = null, reason = "startup" } = {}) {
  const session = autoMountSession;
  if (state.locked) return false;
  if (autoMountInFlight && autoMountActiveSession === session) return false;
  if (!force && autoMountAttempted) return false;
  if (!force && !state.autoMount) return false;

  const prevTail = autoMountTail;
  autoMountInFlight = true;
  autoMountActiveSession = session;
  autoMountAttempted = true;

  let releaseTail;
  const myTail = new Promise((r) => {
    releaseTail = r;
  });
  autoMountTail = myTail;

  try {
    await prevTail;
    if (waitFor) {
      try {
        await waitFor;
      } catch {
        /* ignore */
      }
    }
    if (session !== autoMountSession || state.locked) return false;
    await initMount();
    if (session !== autoMountSession || state.locked) return false;
    if (!state.mount?.available) {
      if (state.autoMount || force) {
        const prefix = reason === "remount" ? "Re-mount skipped" : "Auto-mount skipped";
        toast(`${prefix}: mount driver is not installed`);
      }
      return false;
    }
    if (state.mount.mounted) return true;
    const st = await api.mount.mount();
    if (session !== autoMountSession || state.locked) {
      if (st?.mounted) {
        try {
          const u = await api.mount.unmount();
          if (session === autoMountSession) state.mount = u;
        } catch {
          /* ignore */
        }
      }
      return false;
    }
    state.mount = st;
    await initMount();
    if (session !== autoMountSession || state.locked) return false;
    if (st?.mounted) {
      const prefix = reason === "remount" ? "Drive re-mounted" : "Auto-mounted drive";
      toast(`${prefix} at ${st.mountpoint}`);
      return true;
    }
    return false;
  } catch (e) {
    if (session === autoMountSession && !state.locked) {
      const prefix = reason === "remount" ? "Re-mount failed" : "Auto-mount failed";
      toast(`${prefix}: ${e.message}`);
    }
    return false;
  } finally {
    if (autoMountActiveSession === session) {
      autoMountInFlight = false;
      autoMountActiveSession = -1;
    }
    releaseTail();
  }
}

// Don't yank the UI out from under an open menu/dialog/viewer or an active
// selection — auto-refresh only runs when the user isn't mid-interaction.
function uiBusy() {
  return (
    !$("#modal-root").hidden ||
    !$("#context-menu").hidden ||
    !$("#context-submenu").hidden ||
    !$("#viewer").hidden ||
    isFolderOpBusy() ||
    hasAnySelection()
  );
}

async function refreshViewIfChanged() {
  if (state.locked || isFolderOpBusy() || !state.view) return;
  if (isSearchView() || state.view.kind === "smart" || state.view.kind === "tag") {
    refreshSearchIfOpen();
    return;
  }
  if (state.view.kind !== "folder") return;
  const seq = currentRenderSeq();
  const folderId = state.view.id;
  let listing;
  try {
    listing = await api.folders.contents(folderId);
  } catch {
    return; // folder may have just been removed; the sidebar sync handles it
  }
  if (
    state.locked ||
    isFolderOpBusy() ||
    seq !== currentRenderSeq() ||
    !state.view ||
    state.view.kind !== "folder" ||
    state.view.id !== folderId
  ) {
    return;
  }
  const items = listing.items || [];
  const missing = listing.missing || [];
  if (itemsSignature(items) === state.itemsSig && missingSignature(missing) === state.missingSig) {
    return; // nothing changed: no rebuild
  }
  const v = $("#view");
  const top = v.scrollTop;
  setFolderMissing(missing);
  renderItems(items, "folder");
  v.scrollTop = top; // keep the user's scroll position across the refresh
}

// The mount (and the GUI itself) writes folders/items straight to the DB while
// the page state lives in memory. Poll while a drive is mounted and re-sync, but
// only rebuild the DOM when something actually changed, so idle refreshes cause
// no flicker. Also fires on window focus (e.g. switching back from Explorer).
async function drainMountNotices() {
  try {
    const { notices } = await api.mount.notices();
    for (const n of notices) toast(n);
  } catch {
    /* ignore */
  }
}

async function autoRefresh() {
  if (autoRefreshPending || state.locked || !(state.mount && state.mount.mounted)) return;
  autoRefreshPending = true;
  try {
    await drainMountNotices(); // surface rejected-copy messages even while busy
    if (!state.locked && !document.hidden) {
      void refreshTransfers({ silent: true });
    }
    if (state.locked || document.hidden || uiBusy()) return;
    // Cheap change-token poll first: skip the full folder/items listing when
    // nothing in the library changed since the last refresh.
    let rev = null;
    try {
      rev = (await api.folders.revision()).revision;
    } catch {
      /* fall through to a full fetch on a transient revision-poll error */
    }
    if (state.locked || (rev !== null && rev === lastRevision)) return;
    const folders = await api.folders.list();
    if (state.locked) return;
    if (foldersSignature(folders) !== state.foldersSig) {
      await loadFolders(folders);
      renderPathbar();
    }
    await refreshViewIfChanged();
    lastRevision = rev;
  } catch {
    /* ignore transient refresh errors */
  } finally {
    autoRefreshPending = false;
  }
}

export function bindMountSync() {
  window.addEventListener("focus", autoRefresh);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") autoRefresh();
  });
  setInterval(autoRefresh, AUTO_REFRESH_MS);
}

export async function initMount() {
  const sep = $("[data-mount-sep]");
  const mountBtn = $("[data-action='mount-drive']");
  const unmountBtn = $("[data-action='unmount-drive']");
  let st;
  try {
    st = await api.mount.status();
  } catch {
    st = { available: false, mounted: false, mountpoint: null };
  }
  state.mount = st;
  if (sep) sep.hidden = !st.available;
  if (mountBtn) mountBtn.hidden = !st.available || st.mounted;
  if (unmountBtn) {
    unmountBtn.hidden = !st.available || !st.mounted;
    unmountBtn.textContent = st.mountpoint ? `Unmount Drive (${st.mountpoint})` : "Unmount Drive";
  }
}

export function mountDrive() {
  const def = (state.mount && state.mount.default_mountpoint) || "T:";
  const current = (state.mount && state.mount.mountpoint) || def;
  const isDrive = /^[A-Za-z]:$/.test(def);
  openModal({
    title: "Mount as Drive",
    description: isDrive
      ? "Expose your bookmark folders as a Windows drive (append-only)."
      : "Expose your bookmark folders at a mount folder (append-only).",
    label: isDrive ? "Drive letter" : "Mount folder",
    value: current,
    placeholder: def,
    confirmLabel: "Mount",
    onConfirm: async (raw) => {
      const drive = raw.trim();
      if (!drive) return false;
      try {
        state.mount = await api.mount.mount(drive);
        toast(`Mounted at ${state.mount.mountpoint || drive}`);
        await initMount();
        return true;
      } catch (e) {
        toast(`Mount failed: ${e.message}`);
        return false;
      }
    },
  });
}

async function performUnmount() {
  try {
    state.mount = await api.mount.unmount();
    toast("Drive unmounted");
  } catch (e) {
    toast(`Unmount failed: ${e.message}`);
  }
  await initMount();
  notifyTransferActivity();
}

let unmountChecking = false;

export async function unmountDrive() {
  if (unmountChecking || state.locked) return;
  unmountChecking = true;
  let mountUploads = 0;
  try {
    const data = await api.transfers.list();
    mountUploads = Number(data?.mount_uploads_active) || 0;
  } catch {
    /* fall through and unmount if transfers endpoint is unreachable */
  }
  if (state.locked) {
    unmountChecking = false;
    return;
  }
  if (mountUploads > 0) {
    unmountChecking = false;
    const noun = mountUploads === 1 ? "upload" : "uploads";
    const verb = mountUploads === 1 ? "is" : "are";
    const pronoun = mountUploads === 1 ? "it" : "them";
    openModal({
      title: "Uploads in progress",
      description: `${mountUploads} ${noun} from the mounted drive ${verb} still uploading to Telegram. Unmounting now will interrupt ${pronoun}.`,
      hideInput: true,
      confirmLabel: "Unmount anyway",
      destructive: true,
      onConfirm: async () => {
        await performUnmount();
        return true;
      },
    });
    return;
  }
  try {
    await performUnmount();
  } finally {
    unmountChecking = false;
  }
}
