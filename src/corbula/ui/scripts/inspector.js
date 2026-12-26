import { api } from "/scripts/api.js";
import {
  $,
  state,
  toast,
  FOLDER_DEFAULT_COLOR,
  INSPECTOR_OPEN_KEY,
  humanSize,
  writeStorage,
} from "/scripts/core.js";
import {
  displayName,
  brokenChannelLabel,
  foldersForSearchItem,
  tagsForItem,
  openItemInFolder,
  makeMimeIcon,
  formatShortDate,
  mediaKind,
  typeCode,
} from "/scripts/content.js";
import { navigate, isHomeView } from "/scripts/navigation.js";
import {
  EXTERNAL_PLAYER_ORDER,
  PLAYER_LABELS,
  openFile,
  playInExternalPlayer,
  download,
  downloadFolderItems,
  isVideoFile,
} from "/scripts/viewer.js";
import {
  removeSelectedFromFolder,
  deleteSelectedFolders,
  uploadToFolderPrompt,
} from "/scripts/contextmenu.js";

/* -------- Right-side Details Inspector -------- */
const SVG_NS = "http://www.w3.org/2000/svg";
const CAPTION_COLLAPSE_LEN = 180;
const SHORT_PLAYER_LABELS = {
  vlc: "VLC",
  frame: "Frame",
  mpv: "mpv",
  iina: "IINA",
};

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS
    ? document.createElementNS(SVG_NS, tag)
    : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}

function makeFolderSvg(hasUpload = false) {
  const svg = svgEl("svg", {
    viewBox: "0 0 24 24",
    fill: "currentColor",
    "aria-hidden": "true",
    class: "insp-folder-svg",
  });
  svg.appendChild(
    svgEl("path", {
      d: "M3 6.5A1.5 1.5 0 0 1 4.5 5H9l2 2h8.5A1.5 1.5 0 0 1 21 8.5v9A1.5 1.5 0 0 1 19.5 19h-15A1.5 1.5 0 0 1 3 17.5z",
    }),
  );
  if (hasUpload) {
    svg.appendChild(
      svgEl("path", {
        d: "M12 9.2l2.6 2.6h-1.7v3h-1.8v-3H9.4z",
        fill: "#18181a",
      }),
    );
  }
  return svg;
}

function formatDetailDate(iso) {
  const short = formatShortDate(iso);
  if (short === "—") return "—";
  const m = String(iso || "")
    .trim()
    .match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
  return m ? `${m[1]} ${m[2]} UTC` : short;
}

function resolveUploadChannelLabel(folder, folders = state.folders) {
  if (!folder) return "Not set";
  if (folder.upload_chat_id != null) return brokenChannelLabel(folder.upload_chat_id);
  const byId = new Map((folders || []).map((f) => [f.id, f]));
  const visited = new Set([folder.id]);
  let cur = folder.parent_id != null ? byId.get(folder.parent_id) : null;
  while (cur && !visited.has(cur.id)) {
    visited.add(cur.id);
    if (cur.upload_chat_id != null) {
      return `${brokenChannelLabel(cur.upload_chat_id)} (inherited)`;
    }
    cur = cur.parent_id != null ? byId.get(cur.parent_id) : null;
  }
  return "Not set";
}

function folderAncestorPath(folder, folders = state.folders) {
  if (!folder || folder.parent_id == null) return "Root";
  const byId = new Map((folders || []).map((f) => [f.id, f]));
  const parts = [];
  const visited = new Set([folder.id]);
  let cur = byId.get(folder.parent_id);
  while (cur && !visited.has(cur.id)) {
    visited.add(cur.id);
    parts.push(cur.name);
    cur = cur.parent_id != null ? byId.get(cur.parent_id) : null;
  }
  return parts.length ? parts.reverse().join(" / ") : "Root";
}

function breakdownCategory(msg) {
  const mime = (msg?.mime_type || "").toLowerCase();
  const name = (msg?.file_name || "").toLowerCase();
  if (isVideoFile(mime, name)) return "video";
  if (mime.startsWith("image/")) return "image";
  if (mime.startsWith("audio/")) return "audio";
  return "doc";
}

function locationTypeLabel(st) {
  const view = st?.view;
  if (!view) return "Location";
  if (view.kind === "folder") return "Bookmark folder";
  if (view.kind === "chat") {
    return st.savedMessages && st.savedMessages.chat_id === view.id
      ? "Saved Messages"
      : "Channel";
  }
  if (view.kind === "smart") return "Smart View";
  if (view.kind === "tag") return "Local tag";
  if (view.kind === "place" && view.id === "search") return "Library search";
  if (view.kind === "place" && view.id === "downloads") return "Local downloads";
  return "Location";
}

export function summarizeSelectionForInspector(st = state) {
  const view = st?.view;
  if (view && view.kind === "place" && view.id === "home") {
    return { kind: "home", hidden: true };
  }

  if (view && view.kind === "place" && view.id === "downloads" && st.selectedLocalFile) {
    const file = (st.items || []).find((f) => f && f.name === st.selectedLocalFile);
    if (file) {
      return {
        kind: "local-file",
        file,
        name: file.name,
        mediaKind: mediaKind(file),
        typeCode: typeCode(file),
        sizeText: file.size != null ? humanSize(file.size) : "—",
        dateText: formatDetailDate(file.mtime_iso),
        mimeType: file.mime_type || "—",
      };
    }
  }

  const contentFilesCount = st?.selection?.size || 0;
  const contentFoldersCount = st?.selectedFolders?.size || 0;
  const sidebarFoldersCount = st?.sidebarSelectedFolders?.size || 0;
  const hasContentSel = contentFilesCount > 0 || contentFoldersCount > 0;

  if (hasContentSel || sidebarFoldersCount > 0) {
    const surface = hasContentSel ? "content" : "sidebar";
    const files = hasContentSel
      ? (st.items || []).filter((m) => st.selection.has(`${m.chat_id}:${m.message_id}`))
      : [];
    const byId = new Map((st.folders || []).map((f) => [f.id, f]));
    const folderIdSet = hasContentSel ? st.selectedFolders : st.sidebarSelectedFolders;
    const folders = [];
    for (const id of folderIdSet || []) {
      const f = byId.get(id);
      if (f) folders.push(f);
    }
    const total = files.length + folders.length;

    if (total === 1 && files.length === 1) {
      const msg = files[0];
      const mime = msg.mime_type || "";
      const lowerName = (msg.file_name || "").toLowerCase();
      return {
        kind: "file",
        msg,
        name: displayName(msg),
        mediaKind: mediaKind(msg),
        typeCode: typeCode(msg),
        sizeText: msg.size ? humanSize(msg.size) : "—",
        dateText: formatDetailDate(msg.date_iso),
        channelLabel: brokenChannelLabel(msg.chat_id),
        messageId: msg.message_id,
        mimeType: mime || "—",
        caption: String(msg.text || "").trim(),
        folders: st.source === "search" ? foldersForSearchItem(msg) : [],
        tags: tagsForItem(msg),
        hasThumb: !!msg.has_thumb,
        isVideo: isVideoFile(mime, lowerName),
        externalPlayers: EXTERNAL_PLAYER_ORDER.filter((id) => !!st.externalPlayers?.[id]),
        source: st.source || "",
      };
    }

    if (total === 1 && folders.length === 1) {
      const folder = folders[0];
      const subfolderCount = (st.folders || []).filter((f) => f.parent_id === folder.id).length;
      return {
        kind: "folder",
        folder,
        name: folder.name,
        color: folder.color || FOLDER_DEFAULT_COLOR,
        hasUpload: folder.upload_chat_id != null,
        subfolderCount,
        uploadChannelLabel: resolveUploadChannelLabel(folder, st.folders),
        parentPath: folderAncestorPath(folder, st.folders),
      };
    }

    if (total > 1) {
      const breakdown = { video: 0, image: 0, audio: 0, doc: 0, folder: folders.length };
      let totalBytes = 0;
      for (const m of files) {
        totalBytes += m.size || 0;
        breakdown[breakdownCategory(m)] += 1;
      }
      return {
        kind: "multi",
        count: total,
        fileCount: files.length,
        folderCount: folders.length,
        surface,
        totalBytes,
        totalSizeText: totalBytes ? humanSize(totalBytes) : "—",
        breakdown,
        files,
        folders,
        inFolderView: view?.kind === "folder",
        source: st.source || "",
      };
    }
  }

  const folder =
    view?.kind === "folder" ? (st.folders || []).find((f) => f.id === view.id) || null : null;
  const smartView =
    view?.kind === "smart" ? (st.smartViews || []).find((sv) => sv.id === view.id) || null : null;
  return {
    kind: "context",
    viewKind: view?.kind || "",
    viewId: view?.id ?? null,
    title: view?.title || "Corbula",
    typeLabel: locationTypeLabel(st),
    fileCount: st.shownCount || 0,
    folderCount: st.shownFolders || 0,
    totalBytes: st.shownBytes || 0,
    totalSizeText: st.shownBytes ? humanSize(st.shownBytes) : "—",
    folder,
    uploadChannelLabel: folder ? resolveUploadChannelLabel(folder, st.folders) : null,
    missingCount: view?.kind === "folder" ? (st.missingItems || []).length : 0,
    smartView,
    feedDone: view?.kind === "chat" ? !!st.feed?.done : true,
  };
}

export function applyInspectorLayout() {
  const home = isHomeView();
  const visible = !!state.inspectorOpen && !home && !state.locked;
  const panel = $("#inspector");
  if (panel) panel.hidden = !visible;

  const toggle = $("#toggle-inspector");
  if (toggle) {
    toggle.hidden = false;
    toggle.disabled = home;
    toggle.classList.toggle("active", visible);
    toggle.setAttribute("aria-pressed", String(visible));
    toggle.setAttribute("aria-expanded", String(visible));
    toggle.title = home ? "Inspector unavailable on Home" : "Toggle inspector (Alt+I)";
  }
  return visible;
}

export function toggleInspector(force) {
  const next = typeof force === "boolean" ? force : !state.inspectorOpen;
  state.inspectorOpen = next;
  writeStorage(INSPECTOR_OPEN_KEY, next ? "1" : "0");
  const visible = applyInspectorLayout();
  if (visible) renderInspector();
  else $("#inspector")?.replaceChildren();
  return next;
}

export function clearInspector() {
  const panel = $("#inspector");
  if (panel) {
    panel.replaceChildren();
    panel.hidden = true;
  }
  const toggle = $("#toggle-inspector");
  if (toggle) {
    toggle.classList.remove("active");
    toggle.setAttribute("aria-pressed", "false");
    toggle.setAttribute("aria-expanded", "false");
  }
}

export function bindInspector() {
  applyInspectorLayout();
  $("#toggle-inspector")?.addEventListener("click", () => toggleInspector());
}

/* -------- DOM builders (zero innerHTML) -------- */

function makeHeader(titleText, badgeText = null) {
  const head = document.createElement("div");
  head.className = "insp-head";
  const title = document.createElement("span");
  title.className = "insp-head-title";
  title.textContent = titleText;
  head.appendChild(title);
  const right = document.createElement("div");
  right.className = "insp-head-right";
  if (badgeText) {
    const badge = document.createElement("span");
    badge.className = "insp-badge mono";
    badge.textContent = badgeText;
    right.appendChild(badge);
  }
  const close = document.createElement("button");
  close.type = "button";
  close.className = "insp-close";
  close.setAttribute("aria-label", "Close inspector");
  close.title = "Close inspector (Alt+I)";
  close.textContent = "✕";
  close.addEventListener("click", () => toggleInspector(false));
  right.appendChild(close);
  head.appendChild(right);
  return head;
}

function makeSection(titleText) {
  const sec = document.createElement("section");
  sec.className = "insp-section";
  const h = document.createElement("h3");
  h.className = "insp-section-title";
  h.textContent = titleText;
  sec.appendChild(h);
  return sec;
}

function makeMetaGrid(rows) {
  const dl = document.createElement("dl");
  dl.className = "insp-meta";
  for (const { label, value, mono = false, title = null } of rows) {
    const dt = document.createElement("dt");
    dt.textContent = label;
    const dd = document.createElement("dd");
    if (mono) dd.className = "mono";
    dd.textContent = value;
    dd.title = title || value;
    dl.append(dt, dd);
  }
  return dl;
}

function makeActionBtn(label, onClick, { primary = false, destructive = false, title = null } = {}) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className =
    "insp-btn" + (primary ? " suggested" : "") + (destructive ? " destructive" : "");
  btn.textContent = label;
  if (title) btn.title = title;
  btn.addEventListener("click", onClick);
  return btn;
}

function renderFileInspector(host, info) {
  const nodes = [makeHeader("File details", info.typeCode)];

  const preview = document.createElement("div");
  preview.className = `insp-preview thumb-${info.mediaKind}`;
  preview.appendChild(makeMimeIcon(info.mediaKind));
  const code = document.createElement("span");
  code.className = "insp-preview-code mono";
  code.textContent = info.typeCode;
  preview.appendChild(code);
  if (info.hasThumb) {
    const img = document.createElement("img");
    img.loading = "lazy";
    img.decoding = "async";
    img.draggable = false;
    img.alt = "";
    img.onload = () => preview.classList.add("has-img");
    img.onerror = () => {
      preview.classList.remove("has-img");
      img.remove();
    };
    img.src = api.thumbUrl(info.msg.chat_id, info.msg.message_id);
    preview.appendChild(img);
  }
  nodes.push(preview);

  const nameBlock = document.createElement("div");
  nameBlock.className = "insp-name-block";
  const name = document.createElement("div");
  name.className = "insp-name";
  name.textContent = info.name;
  name.title = info.name;
  nameBlock.appendChild(name);
  const sub = document.createElement("div");
  sub.className = "insp-mime mono";
  sub.textContent = info.mimeType;
  sub.title = info.mimeType;
  nameBlock.appendChild(sub);
  nodes.push(nameBlock);

  const actions = document.createElement("div");
  actions.className = "insp-actions";
  actions.appendChild(makeActionBtn("Open", () => openFile(info.msg), { primary: true }));
  actions.appendChild(makeActionBtn("Download", () => download(info.msg)));
  if (info.isVideo && info.externalPlayers.length) {
    for (const id of info.externalPlayers) {
      actions.appendChild(
        makeActionBtn(
          SHORT_PLAYER_LABELS[id] || PLAYER_LABELS[id] || id,
          () => playInExternalPlayer(info.msg, id),
          { title: `Open in ${PLAYER_LABELS[id] || id}` },
        ),
      );
    }
  }
  nodes.push(actions);

  const metaSec = makeSection("Metadata");
  metaSec.appendChild(
    makeMetaGrid([
      { label: "Size", value: info.sizeText, mono: true },
      { label: "Date", value: info.dateText, mono: true },
      { label: "Channel", value: info.channelLabel },
      { label: "Message", value: `#${info.messageId}`, mono: true },
    ]),
  );
  nodes.push(metaSec);

  if (info.caption) {
    const capSec = makeSection("Caption");
    const capBox = document.createElement("div");
    capBox.className = "insp-caption";
    const capText = document.createElement("span");
    capText.className = "insp-caption-text";
    const isLong = info.caption.length > CAPTION_COLLAPSE_LEN;
    if (isLong) capText.classList.add("clamped");
    capText.textContent = info.caption;
    capBox.appendChild(capText);
    capSec.appendChild(capBox);
    if (isLong) {
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "insp-caption-toggle";
      toggle.setAttribute("aria-expanded", "false");
      toggle.textContent = "Show more";
      toggle.addEventListener("click", () => {
        const expanded = !capText.classList.toggle("clamped");
        toggle.setAttribute("aria-expanded", String(expanded));
        toggle.textContent = expanded ? "Show less" : "Show more";
      });
      capSec.appendChild(toggle);
    }
    nodes.push(capSec);
  }

  if (info.folders.length) {
    const folderSec = makeSection("Folders");
    const pills = document.createElement("div");
    pills.className = "insp-pills";
    for (const f of info.folders) {
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = "folder-pill";
      pill.title = `Show in “${f.name}”`;
      const dot = document.createElement("span");
      dot.className = "folder-pill-dot";
      dot.style.background = f.color || FOLDER_DEFAULT_COLOR;
      const label = document.createElement("span");
      label.className = "folder-pill-name";
      label.textContent = f.name;
      pill.append(dot, label);
      pill.addEventListener("click", () => openItemInFolder(f, info.msg));
      pills.appendChild(pill);
    }
    folderSec.appendChild(pills);
    nodes.push(folderSec);
  }

  if (info.tags.length) {
    const tagSec = makeSection("Tags");
    const pills = document.createElement("div");
    pills.className = "insp-pills";
    for (const tag of info.tags) {
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = "tag-pill";
      pill.textContent = `#${tag}`;
      pill.title = `Show items tagged #${tag}`;
      pill.addEventListener("click", () => navigate({ kind: "tag", id: tag, title: `#${tag}` }));
      pills.appendChild(pill);
    }
    tagSec.appendChild(pills);
    nodes.push(tagSec);
  }

  host.replaceChildren(...nodes);
}

function renderFolderSelectionInspector(host, info) {
  const nodes = [makeHeader("Folder details", "DIR")];

  const preview = document.createElement("div");
  preview.className = "insp-preview thumb-folder";
  const glyph = makeFolderSvg(info.hasUpload);
  glyph.style.color = info.color;
  preview.appendChild(glyph);
  nodes.push(preview);

  const nameBlock = document.createElement("div");
  nameBlock.className = "insp-name-block";
  const name = document.createElement("div");
  name.className = "insp-name";
  name.textContent = info.name;
  name.title = info.name;
  nameBlock.appendChild(name);
  nodes.push(nameBlock);

  const actions = document.createElement("div");
  actions.className = "insp-actions";
  actions.appendChild(
    makeActionBtn(
      "Open folder",
      () => navigate({ kind: "folder", id: info.folder.id, title: info.folder.name }),
      { primary: true },
    ),
  );
  actions.appendChild(makeActionBtn("Upload here", () => uploadToFolderPrompt(info.folder)));
  nodes.push(actions);

  const metaSec = makeSection("Metadata");
  metaSec.appendChild(
    makeMetaGrid([
      { label: "Location", value: info.parentPath },
      { label: "Subfolders", value: String(info.subfolderCount), mono: true },
      { label: "Upload to", value: info.uploadChannelLabel },
    ]),
  );
  nodes.push(metaSec);

  host.replaceChildren(...nodes);
}

function renderMultiInspector(host, info) {
  const nodes = [makeHeader("Selection", `${info.count}`)];

  const summary = document.createElement("div");
  summary.className = "insp-multi-summary";
  const headline = document.createElement("div");
  headline.className = "insp-name";
  headline.textContent = `${info.count} items selected`;
  summary.appendChild(headline);
  if (info.totalBytes > 0) {
    const size = document.createElement("div");
    size.className = "insp-mime mono";
    size.textContent = `Total ${info.totalSizeText}`;
    summary.appendChild(size);
  }
  nodes.push(summary);

  const breakdownRows = [];
  if (info.breakdown.video) breakdownRows.push({ label: "Video", value: String(info.breakdown.video), mono: true });
  if (info.breakdown.image) breakdownRows.push({ label: "Image", value: String(info.breakdown.image), mono: true });
  if (info.breakdown.audio) breakdownRows.push({ label: "Audio", value: String(info.breakdown.audio), mono: true });
  if (info.breakdown.doc) breakdownRows.push({ label: "Doc", value: String(info.breakdown.doc), mono: true });
  if (info.breakdown.folder) breakdownRows.push({ label: "Folders", value: String(info.breakdown.folder), mono: true });

  if (breakdownRows.length) {
    const sec = makeSection("Breakdown");
    sec.appendChild(makeMetaGrid(breakdownRows));
    nodes.push(sec);
  }

  const actions = document.createElement("div");
  actions.className = "insp-actions";
  if (info.fileCount > 0) {
    actions.appendChild(
      makeActionBtn(
        "Download selected",
        () => downloadFolderItems(info.files, `${info.fileCount} items`),
        { primary: true },
      ),
    );
  }
  if (info.inFolderView && info.fileCount > 0 && info.folderCount === 0) {
    actions.appendChild(
      makeActionBtn("Remove from folder", () => removeSelectedFromFolder(), { destructive: true }),
    );
  } else if (info.folderCount > 0) {
    const deleteLabel =
      info.inFolderView && info.fileCount > 0
        ? "Remove & delete…"
        : info.folderCount === 1
          ? "Delete folder…"
          : "Delete folders…";
    actions.appendChild(
      makeActionBtn(
        deleteLabel,
        () =>
          deleteSelectedFolders({
            surface: info.surface,
            alsoUnlinkFiles: info.inFolderView && info.fileCount > 0,
          }),
        { destructive: true },
      ),
    );
  }
  if (actions.children.length) nodes.push(actions);

  host.replaceChildren(...nodes);
}

function renderLocalFileInspector(host, info) {
  const nodes = [makeHeader("Downloaded file", info.typeCode)];

  const preview = document.createElement("div");
  preview.className = `insp-preview thumb-${info.mediaKind}`;
  preview.appendChild(makeMimeIcon(info.mediaKind));
  const code = document.createElement("span");
  code.className = "insp-preview-code mono";
  code.textContent = info.typeCode;
  preview.appendChild(code);
  nodes.push(preview);

  const nameBlock = document.createElement("div");
  nameBlock.className = "insp-name-block";
  const name = document.createElement("div");
  name.className = "insp-name";
  name.textContent = info.name;
  name.title = info.name;
  nameBlock.appendChild(name);
  nodes.push(nameBlock);

  const actions = document.createElement("div");
  actions.className = "insp-actions";
  actions.appendChild(
    makeActionBtn(
      "Open",
      () => api.downloads.openLocal(info.file.name).catch((e) => toast(`Open failed: ${e.message}`)),
      { primary: true },
    ),
  );
  actions.appendChild(
    makeActionBtn(
      "Show in folder",
      () => api.downloads.revealLocal(info.file.name).catch((e) => toast(`Reveal failed: ${e.message}`)),
    ),
  );
  nodes.push(actions);

  const metaSec = makeSection("Metadata");
  metaSec.appendChild(
    makeMetaGrid([
      { label: "Size", value: info.sizeText, mono: true },
      { label: "Modified", value: info.dateText, mono: true },
      { label: "Type", value: info.mimeType, mono: true },
    ]),
  );
  nodes.push(metaSec);

  host.replaceChildren(...nodes);
}

function renderContextInspector(host, info) {
  const nodes = [makeHeader(info.typeLabel)];

  const nameBlock = document.createElement("div");
  nameBlock.className = "insp-name-block";
  const name = document.createElement("div");
  name.className = "insp-name";
  name.textContent = info.title;
  name.title = info.title;
  nameBlock.appendChild(name);
  nodes.push(nameBlock);

  const rows = [];
  if (info.folderCount > 0) {
    rows.push({ label: "Folders", value: String(info.folderCount), mono: true });
  }
  rows.push({
    label: info.viewKind === "chat" && !info.feedDone ? "Loaded" : "Files",
    value: String(info.fileCount),
    mono: true,
  });
  rows.push({ label: "Size", value: info.totalSizeText, mono: true });
  if (info.folder) {
    rows.push({ label: "Upload to", value: info.uploadChannelLabel });
    if (info.missingCount > 0) {
      rows.push({ label: "Broken", value: String(info.missingCount), mono: true });
    }
  }
  if (info.smartView) {
    const sv = info.smartView;
    if (sv.query) rows.push({ label: "Query", value: sv.query });
    if (sv.kind) rows.push({ label: "Kind", value: sv.kind });
    if (sv.tags?.length) rows.push({ label: "Tags", value: sv.tags.map((t) => `#${t}`).join(" ") });
  }

  const sec = makeSection("Overview");
  sec.appendChild(makeMetaGrid(rows));
  nodes.push(sec);

  const hint = document.createElement("p");
  hint.className = "insp-hint";
  hint.textContent = "Select a file to inspect metadata, tags, and quick actions.";
  nodes.push(hint);

  host.replaceChildren(...nodes);
}

export function renderInspector() {
  const visible = applyInspectorLayout();
  const host = $("#inspector");
  if (!host) return;
  if (!visible || state.locked) {
    host.replaceChildren();
    return;
  }
  const summary = summarizeSelectionForInspector(state);
  if (summary.kind === "home") {
    host.hidden = true;
    host.replaceChildren();
    return;
  }
  if (summary.kind === "file") renderFileInspector(host, summary);
  else if (summary.kind === "folder") renderFolderSelectionInspector(host, summary);
  else if (summary.kind === "multi") renderMultiInspector(host, summary);
  else if (summary.kind === "local-file") renderLocalFileInspector(host, summary);
  else renderContextInspector(host, summary);
}
