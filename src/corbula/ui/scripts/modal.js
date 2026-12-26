import { api } from "/scripts/api.js";
import { $, toast } from "/scripts/core.js";

/* -------- Modal -------- */
let modalConfirmHandler = null;

export function bindModal() {
  const root = $("#modal-root");
  root.addEventListener("click", (ev) => {
    if (ev.target.matches("[data-modal-dismiss]")) closeModal();
  });
  const saveBtn = $("#modal-save");
  saveBtn.addEventListener("click", async () => {
    if (!modalConfirmHandler || saveBtn.disabled) return;
    saveBtn.disabled = true;
    const handler = modalConfirmHandler;
    try {
      const ok = await handler($("#modal-input").value);
      if (ok !== false && modalConfirmHandler === handler) closeModal();
    } finally {
      saveBtn.disabled = false;
    }
  });
  $("#modal-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") { ev.preventDefault(); $("#modal-save").click(); }
    if (ev.key === "Escape") { ev.stopPropagation(); closeModal(); }
  });
}

export function openModal({
  title,
  description = "",
  label = "Name",
  value = "",
  placeholder = "",
  readonly = false,
  hideInput = false,
  meta = null,
  confirmLabel = "Save",
  destructive = false,
  onConfirm,
}) {
  $("#modal-title").textContent = title;
  $("#modal-description").textContent = description;
  $("#modal-description").hidden = !description;
  $("#modal-label").textContent = label;
  $("#modal-label").hidden = hideInput || !label;
  const input = $("#modal-input");
  input.hidden = !!hideInput;
  input.value = value;
  input.placeholder = placeholder;
  input.readOnly = readonly;
  const metaEl = $("#modal-meta");
  metaEl.hidden = !meta;
  if (!meta) {
    metaEl.replaceChildren();
  } else if (Array.isArray(meta)) {
    metaEl.replaceChildren(...meta);
  } else if (meta instanceof Node) {
    metaEl.replaceChildren(meta);
  } else {
    metaEl.textContent = String(meta);
  }
  const save = $("#modal-save");
  save.disabled = false;
  save.textContent = confirmLabel;
  save.classList.toggle("destructive", destructive);
  save.classList.toggle("suggested", !destructive);
  modalConfirmHandler = onConfirm;
  $("#modal-root").hidden = false;
  setTimeout(() => {
    if (!$("#modal-root").hidden) (hideInput ? save : input).focus();
  }, 0);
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
  const defaultCode = document.createElement("code");
  defaultCode.textContent = current.default_path;
  openModal({
    title: "Set Download Path",
    description: "Choose where opened files are saved.",
    label: "Folder path",
    value: current.is_custom ? current.path : "",
    placeholder: current.default_path,
    meta: ["Default: ", defaultCode],
    confirmLabel: "Save",
    onConfirm: async (raw) => {
      const path = raw.trim();
      if (!path) return false;
      return saveDownloadsPath(path);
    },
  });
}
