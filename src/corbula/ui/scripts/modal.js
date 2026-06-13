import { api } from "/scripts/api.js";
import { $, toast, escapeHTML } from "/scripts/core.js";

/* -------- Modal -------- */
let modalConfirmHandler = null;

export function bindModal() {
  const root = $("#modal-root");
  root.addEventListener("click", (ev) => {
    if (ev.target.matches("[data-modal-dismiss]")) closeModal();
  });
  $("#modal-save").addEventListener("click", async () => {
    if (!modalConfirmHandler) return;
    const ok = await modalConfirmHandler($("#modal-input").value);
    if (ok !== false) closeModal();
  });
  $("#modal-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); $("#modal-save").click(); }
    if (ev.key === "Escape") closeModal();
  });
}

export function openModal({
  title,
  description = "",
  label = "Name",
  value = "",
  placeholder = "",
  readonly = false,
  meta = null,
  confirmLabel = "Save",
  destructive = false,
  onConfirm,
}) {
  $("#modal-title").textContent = title;
  $("#modal-description").textContent = description;
  $("#modal-description").hidden = !description;
  $("#modal-label").textContent = label;
  $("#modal-label").hidden = !label;
  const input = $("#modal-input");
  input.value = value;
  input.placeholder = placeholder;
  input.readOnly = readonly;
  $("#modal-meta").hidden = !meta;
  $("#modal-meta").innerHTML = meta || "";
  const save = $("#modal-save");
  save.textContent = confirmLabel;
  save.classList.toggle("destructive", destructive);
  save.classList.toggle("suggested", !destructive);
  modalConfirmHandler = onConfirm;
  $("#modal-root").hidden = false;
  setTimeout(() => input.focus(), 0);
}

export function closeModal() {
  $("#modal-root").hidden = true;
  modalConfirmHandler = null;
}

async function saveDownloadsPath(path) {
  try {
    const updated = await api.settings.setDownloadsPath(path);
    toast(`Downloads → ${updated.path}`);
    return true;
  } catch (e) {
    toast(`Save failed: ${e.message}`);
    return false;
  }
}

export async function openDownloadsPathDialog() {
  const picker = window.pywebview?.api?.pick_folder;
  if (picker) {
    const path = await picker();
    if (path) await saveDownloadsPath(path);
    return; // null = user cancelled the native dialog
  }
  // No pywebview bridge (e.g. plain-browser dev): fall back to a text prompt.
  let current;
  try {
    current = await api.settings.getDownloadsPath();
  } catch (e) {
    toast(`Failed to load settings: ${e.message}`);
    return;
  }
  openModal({
    title: "Set Download Path",
    description: "Choose where opened files are saved.",
    label: "Folder path",
    value: current.is_custom ? current.path : "",
    placeholder: current.default_path,
    meta: `Default: <code>${escapeHTML(current.default_path)}</code>`,
    confirmLabel: "Save",
    onConfirm: async (raw) => {
      const path = raw.trim();
      if (!path) return false;
      return saveDownloadsPath(path);
    },
  });
}
