import { api } from "/scripts/api.js";
import { $, state, toast, humanSize } from "/scripts/core.js";
import { PLAYER_LABELS } from "/scripts/viewer.js";

let healthSeq = 0;
let lastHealth = null;

export function summarizeHealthRows(data) {
  if (!data) return [];
  const rows = [];

  rows.push({
    key: "cryptg",
    label: "Streaming crypto (cryptg)",
    badge: data.cryptg_available ? "Active" : "Missing",
    tone: data.cryptg_available ? "ok" : "error",
    detail: data.cryptg_available
      ? "Native AES-IGE acceleration enabled"
      : "Slow pure-Python AES fallback active — reinstall with cryptg",
  });

  const ff = data.ffmpeg || {};
  let ffBadge = "Missing";
  let ffTone = "warn";
  let ffDetail = "Install ffmpeg & ffprobe for MKV/AVI transcoding and subtitles";
  if (ff.available) {
    ffBadge = ff.version
      ? (/^\d/.test(ff.version) ? `v${ff.version}` : ff.version)
      : "Installed";
    ffTone = "ok";
    ffDetail = "ffmpeg and ffprobe ready";
  } else if (ff.ffmpeg_available || ff.ffprobe_available) {
    ffBadge = "Partial";
    ffTone = "warn";
    ffDetail = ff.ffmpeg_available ? "ffprobe not found on PATH" : "ffmpeg not found on PATH";
  }
  rows.push({
    key: "ffmpeg",
    label: "FFmpeg / FFprobe",
    badge: ffBadge,
    tone: ffTone,
    detail: ffDetail,
  });

  const pl = data.players || {};
  const detected = Array.isArray(pl.detected) ? pl.detected : [];
  const prefLabel = PLAYER_LABELS[pl.preferred] || pl.preferred || "Built-in";
  const prefMissing =
    Boolean(pl.preferred && pl.preferred !== "builtin" && !pl.available?.[pl.preferred]);
  rows.push({
    key: "players",
    label: "External players",
    badge: detected.length ? detected.join(" · ") : "Built-in only",
    tone: prefMissing ? "warn" : detected.length ? "ok" : "muted",
    detail: prefMissing
      ? `Default: ${prefLabel} (not installed — using Built-in)`
      : detected.length
        ? `Default: ${prefLabel}`
        : "None detected (supports VLC, Frame Player, mpv, IINA)",
  });

  const m = data.mount || {};
  const autoLabel = m.auto_mount ? "On" : "Off";
  let mountBadge = "Unavailable";
  let mountTone = "muted";
  let mountDetail = m.hint || `${m.backend || "Mount"} driver not installed`;
  if (m.mounted) {
    mountBadge = "Mounted";
    mountTone = "ok";
    mountDetail = `${m.backend} at ${m.mountpoint} · Auto-mount: ${autoLabel}`;
  } else if (m.available) {
    mountBadge = "Ready";
    mountTone = "ok";
    mountDetail = `${m.backend} (${m.default_mountpoint}) · Auto-mount: ${autoLabel}`;
  }
  rows.push({
    key: "mount",
    label: "Drive mount",
    badge: mountBadge,
    tone: mountTone,
    detail: mountDetail,
  });

  const fg = data.flood_gate || {};
  rows.push({
    key: "flood_gate",
    label: "Telegram FloodGate",
    badge: fg.active ? `Wait ${fg.wait_seconds}s` : "Clear",
    tone: fg.active ? "warn" : "ok",
    detail: fg.active
      ? "Rate-limit backoff active; calls pause automatically"
      : "No active Telegram rate limit",
  });

  const tc = data.thumbnail_cache || {};
  const tcFiles = Number(tc.files) || 0;
  const tcBytes = Number(tc.bytes) || 0;
  const tcCap = Number(tc.max_bytes) || 0;
  rows.push({
    key: "thumbnail_cache",
    label: "Thumbnail cache",
    badge: humanSize(tcBytes),
    tone: "muted",
    detail: `${tcFiles} file${tcFiles === 1 ? "" : "s"} · Cap: ${tcCap > 0 ? humanSize(tcCap) : "Unlimited"}`,
  });

  const logs = data.logs || {};
  const logFiles = Number(logs.files) || 0;
  const logBytes = Number(logs.total_bytes) || 0;
  rows.push({
    key: "logs",
    label: "Application logs",
    badge: logs.exists || logFiles > 0 ? humanSize(logBytes) : "Empty",
    tone: "muted",
    detail: `${logFiles} file${logFiles === 1 ? "" : "s"} (${logs.level || "INFO"}) · ${logs.path || "app.log"}`,
  });

  const dbBytes = Number(data.database?.bytes) || 0;
  rows.push({
    key: "database",
    label: "Local database",
    badge: humanSize(dbBytes),
    tone: "muted",
    detail: "SQLite metadata + WAL",
  });

  return rows;
}

function redactMountpoint(target) {
  if (!target) return target;
  return /^[A-Za-z]:$/.test(target) ? target : "<local path>";
}

export function formatHealthCopyText(data) {
  if (!data) return "";
  const sanitized = data.mount
    ? {
        ...data,
        mount: {
          ...data.mount,
          mountpoint: redactMountpoint(data.mount.mountpoint),
          default_mountpoint: redactMountpoint(data.mount.default_mountpoint),
        },
      }
    : data;
  const lines = [
    `Corbula ${data.version || ""} (Python ${data.python_version || "?"}, ${data.platform || "?"})`.trim(),
  ];
  for (const row of summarizeHealthRows(sanitized)) {
    // Strip the absolute local path on the logs line before copying for sharing.
    const detail = row.key === "logs" ? row.detail.replace(/ · .*$/, "") : row.detail;
    lines.push(`- ${row.label}: ${row.badge} (${detail})`);
  }
  return lines.join("\n");
}

function renderHealth(data) {
  const meta = $("#health-meta");
  if (meta) {
    meta.textContent = `Corbula ${data.version} · Python ${data.python_version} · ${data.platform}`;
  }
  const copyBtn = $("#health-copy");
  if (copyBtn) copyBtn.disabled = false;
  const list = $("#health-rows");
  if (!list) return;
  const nodes = summarizeHealthRows(data).map((row) => {
    const item = document.createElement("div");
    item.className = "health-row";

    const head = document.createElement("div");
    head.className = "health-row-head";
    const name = document.createElement("span");
    name.className = "health-name";
    name.textContent = row.label;
    const badge = document.createElement("span");
    badge.className = `health-badge ${row.tone}`;
    badge.textContent = row.badge;
    head.append(name, badge);

    const detail = document.createElement("p");
    detail.className = "health-detail";
    detail.textContent = row.detail;
    detail.title = row.detail;

    item.append(head, detail);
    return item;
  });
  list.replaceChildren(...nodes);
}

async function loadHealth() {
  const seq = ++healthSeq;
  const errEl = $("#health-error");
  const meta = $("#health-meta");
  const refreshBtn = $("#health-refresh");
  if (errEl) errEl.hidden = true;
  if (meta && !lastHealth) meta.textContent = "Checking system environment…";
  if (refreshBtn) refreshBtn.disabled = true;
  try {
    const data = await api.settings.getSystemHealth();
    if (seq !== healthSeq || state.locked) return;
    lastHealth = data;
    renderHealth(data);
  } catch (e) {
    if (seq !== healthSeq || state.locked) return;
    if (meta && !lastHealth) meta.textContent = "";
    if (errEl) {
      errEl.textContent = e.message || "Failed to load system health";
      errEl.hidden = false;
    }
  } finally {
    if (seq === healthSeq && refreshBtn) refreshBtn.disabled = false;
  }
}

export async function openHealthModal() {
  if (state.locked) return;
  const modal = $("#health-modal");
  if (!modal) return;
  modal.hidden = false;
  setTimeout(() => {
    if (!state.locked && !modal.hidden) {
      $("#health-modal button[data-health-dismiss]")?.focus?.();
    }
  }, 0);
  await loadHealth();
}

export function closeHealthModal() {
  healthSeq++;
  lastHealth = null;
  const modal = $("#health-modal");
  if (modal) modal.hidden = true;
  const meta = $("#health-meta");
  if (meta) meta.textContent = "";
  const errEl = $("#health-error");
  if (errEl) {
    errEl.textContent = "";
    errEl.hidden = true;
  }
  const refreshBtn = $("#health-refresh");
  if (refreshBtn) refreshBtn.disabled = false;
  const copyBtn = $("#health-copy");
  if (copyBtn) copyBtn.disabled = true;
  $("#health-rows")?.replaceChildren();
}

async function copyHealthSummary() {
  if (!lastHealth) return;
  const text = formatHealthCopyText(lastHealth);
  let ok = false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      ok = true;
    }
  } catch {
    /* fallback below */
  }
  if (!ok) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;opacity:0";
      document.body.appendChild(ta);
      ta.select();
      ok = document.execCommand("copy");
      ta.remove();
    } catch {
      ok = false;
    }
  }
  if (!state.locked) toast(ok ? "Copied diagnostics summary" : "Copy failed");
}

export function bindHealth() {
  const modal = $("#health-modal");
  if (!modal) return;
  modal.addEventListener("click", (ev) => {
    if (ev.target.matches("[data-health-dismiss]")) closeHealthModal();
  });
  $("#health-refresh")?.addEventListener("click", () => {
    void loadHealth();
  });
  $("#health-copy")?.addEventListener("click", () => {
    void copyHealthSummary();
  });
}
