import { api } from "/scripts/api.js";
import { $, state, toast } from "/scripts/core.js";
import { itemsSignature, renderItems } from "/scripts/content.js";
import { foldersSignature, loadFolders } from "/scripts/sidebar.js";
import { renderPathbar } from "/scripts/navigation.js";
import { openModal } from "/scripts/modal.js";

/* -------- Mount as drive (WinFsp / FUSE) -------- */
const AUTO_REFRESH_MS = 3000;
let autoRefreshPending = false;
let lastRevision = null;

// Don't yank the UI out from under an open menu/dialog/viewer or an active
// selection — auto-refresh only runs when the user isn't mid-interaction.
function uiBusy() {
  return (
    !$("#modal-root").hidden ||
    !$("#context-menu").hidden ||
    !$("#context-submenu").hidden ||
    !$("#viewer").hidden ||
    state.selection.size > 0
  );
}

async function refreshViewIfChanged() {
  if (!state.view || state.view.kind !== "folder") return;
  let items;
  try {
    items = (await api.folders.contents(state.view.id)).items;
  } catch {
    return; // folder may have just been removed; the sidebar sync handles it
  }
  if (itemsSignature(items) === state.itemsSig) return; // nothing changed: no rebuild
  const v = $("#view");
  const top = v.scrollTop;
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
  if (autoRefreshPending || !(state.mount && state.mount.mounted)) return;
  autoRefreshPending = true;
  try {
    await drainMountNotices(); // surface rejected-copy messages even while busy
    if (document.hidden || uiBusy()) return;
    // Cheap change-token poll first: skip the full folder/items listing when
    // nothing in the library changed since the last refresh.
    let rev = null;
    try {
      rev = (await api.folders.revision()).revision;
    } catch {
      /* fall through to a full fetch on a transient revision-poll error */
    }
    if (rev !== null && rev === lastRevision) return;
    const folders = await api.folders.list();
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

export async function unmountDrive() {
  try {
    state.mount = await api.mount.unmount();
    toast("Drive unmounted");
  } catch (e) {
    toast(`Unmount failed: ${e.message}`);
  }
  await initMount();
}
