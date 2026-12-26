import { api } from "/scripts/api.js";
import { $, CAN_HEVC, state, toast } from "/scripts/core.js";
import { displayName } from "/scripts/content.js";
import { notifyTransferActivity } from "/scripts/transfers.js";

export const EXTERNAL_PLAYER_ORDER = ["vlc", "frame", "mpv", "iina"];

export const PLAYER_LABELS = {
  builtin: "Built-in media player",
  vlc: "VLC",
  frame: "Frame Player",
  mpv: "mpv",
  iina: "IINA",
};

export function resolveVideoPlayer(preferred, available = {}) {
  if (EXTERNAL_PLAYER_ORDER.includes(preferred) && available?.[preferred]) {
    return preferred;
  }
  return "builtin";
}

export function buildPlayerSelectOptions(preferred, available = {}) {
  const normAvail = Object.fromEntries(
    EXTERNAL_PLAYER_ORDER.map((id) => [id, !!available?.[id]]),
  );
  const effectivePlayer = resolveVideoPlayer(preferred, normAvail);
  const options = [
    { value: "builtin", label: PLAYER_LABELS.builtin, disabled: false },
    ...EXTERNAL_PLAYER_ORDER.map((id) => ({
      value: id,
      label: normAvail[id] ? PLAYER_LABELS[id] : `${PLAYER_LABELS[id]} (not installed)`,
      disabled: !normAvail[id],
    })),
  ];
  let fallbackNotice = "";
  if (preferred && preferred !== "builtin" && effectivePlayer === "builtin") {
    const label = PLAYER_LABELS[preferred] || preferred;
    fallbackNotice = `Saved preference (${label}) is not installed — using ${PLAYER_LABELS.builtin}.`;
  }
  return { options, selectedValue: effectivePlayer, effectivePlayer, fallbackNotice };
}

export async function loadPreferredPlayer() {
  try {
    const res = await api.settings.getPreferredPlayer();
    state.preferredPlayer = res?.player || "builtin";
    state.externalPlayers = Object.fromEntries(
      EXTERNAL_PLAYER_ORDER.map((id) => [id, !!res?.available?.[id]]),
    );
  } catch {
    state.preferredPlayer = "builtin";
    state.externalPlayers = { vlc: false, frame: false, mpv: false, iina: false };
  }
}

/* -------- Open / view -------- */
export function openFile(msg) {
  if (isVideoFile(msg.mime_type || "", (msg.file_name || "").toLowerCase())) {
    const target = resolveVideoPlayer(state.preferredPlayer, state.externalPlayers);
    if (target !== "builtin") {
      return playInExternalPlayer(msg, target, { fallbackToBuiltin: true });
    }
  }
  if (viewerKind(msg)) return openViewer(msg);
  return startDownload(msg, { open: true });
}

export function openBuiltinViewer(msg) {
  if (viewerKind(msg)) return openViewer(msg);
  return startDownload(msg, { open: true });
}

export function needsTranscode(mime, name) {
  return (
    mime === "video/x-matroska" ||
    mime === "video/x-msvideo" ||
    name.endsWith(".mkv") ||
    name.endsWith(".avi")
  );
}

const VIDEO_EXTS = [".mkv", ".avi", ".mp4", ".m4v", ".mov", ".webm"];

// Any video file — used to offer "Open in VLC" for every container (mp4, mov…),
// not just the mkv/avi ones the built-in player has to transcode. VLC reads the
// raw seekable /media stream and decodes anything.
export function isVideoFile(mime, name) {
  return mime.startsWith("video/") || VIDEO_EXTS.some((ext) => name.endsWith(ext));
}

function viewerKind(msg) {
  const mime = msg.mime_type || "";
  const name = (msg.file_name || "").toLowerCase();
  if (needsTranscode(mime, name)) return "video-transcode";
  if (mime.startsWith("image/")) return "image";
  // Match by extension too: Telegram often delivers mp4 as a document with an
  // empty/non-video mime, which would otherwise fall through to download.
  if (isVideoFile(mime, name)) return "video";
  if (mime.startsWith("audio/")) return "audio";
  if (mime === "application/pdf") return "pdf";
  return null;
}

export function canQuickLook(msg) {
  return !!(msg && typeof msg === "object") && viewerKind(msg) !== null;
}

export function effectiveMediaTime(currentTime, seekBase = 0) {
  const base = Number.isFinite(seekBase) ? seekBase : 0;
  const cur = Number.isFinite(currentTime) ? currentTime : 0;
  return Math.max(0, base + cur);
}

let viewerMsg = null;
let viewerSubIndex = null; // selected subtitle stream index, or null = off
let viewerDuration = null; // container duration (s) from /tracks, for seek math
let viewerSeekBase = 0; // media timestamp (s) where the current transcoded stream starts
let viewerSubStart = 0; // media-time (s) the loaded cue window starts at
let viewerSubEnd = 0; // media-time (s) the loaded cue window runs out at
let viewerSubSeq = 0; // monotonic generation for subtitle <track> loads
let viewerSubLoadingSeq = 0; // non-zero while that specific load is in flight
let pendingReset = Promise.resolve(); // serializes resetStreams() before new streams/VLC
let openSeq = 0;
const SUBTITLE_SEEK_MARGIN = 10; // load a bit before now so the active cue shows
const SUBTITLE_WINDOW = 180; // seconds of cues fetched per request
const SUBTITLE_REFRESH_AHEAD = 30; // refetch when this close to the window end

function queueResetStreams() {
  pendingReset = pendingReset
    .catch(() => {})
    .then(() => api.resetStreams().catch(() => {}));
  return pendingReset;
}

export function bindViewer() {
  $("#viewer").addEventListener("click", (ev) => {
    if (ev.target.matches("[data-viewer-dismiss]")) closeViewer();
  });
  $("#viewer-download").addEventListener("click", () => {
    if (viewerMsg) download(viewerMsg);
  });
  $("#viewer-open-vlc")?.addEventListener("click", () => {
    if (viewerMsg) playInVlc(viewerMsg);
  });
  $("#viewer-open-frame")?.addEventListener("click", () => {
    if (viewerMsg) playInFrame(viewerMsg);
  });
  $("#viewer-open-mpv")?.addEventListener("click", () => {
    if (viewerMsg) playInMpv(viewerMsg);
  });
  $("#viewer-open-iina")?.addEventListener("click", () => {
    if (viewerMsg) playInIina(viewerMsg);
  });
  $("#viewer-hint-vlc")?.addEventListener("click", () => {
    if (viewerMsg) playInVlc(viewerMsg);
  });
  $("#viewer-hint-frame")?.addEventListener("click", () => {
    if (viewerMsg) playInFrame(viewerMsg);
  });
  $("#viewer-hint-mpv")?.addEventListener("click", () => {
    if (viewerMsg) playInMpv(viewerMsg);
  });
  $("#viewer-hint-iina")?.addEventListener("click", () => {
    if (viewerMsg) playInIina(viewerMsg);
  });
  $("#viewer-hint-dismiss").addEventListener("click", () => {
    $("#viewer-hint").hidden = true;
  });
}

// Hand the raw streaming URL to an allowlisted external player (VLC or Frame
// Player). Closing the built-in viewer first + awaiting one serialized stream
// reset frees the Telegram download without racing.
export async function playInExternalPlayer(msg, player, { fallbackToBuiltin = false } = {}) {
  if (!$("#viewer").hidden || viewerMsg) closeViewer({ reset: false });
  const seq = ++openSeq;
  const label = PLAYER_LABELS[player] || player;
  try {
    await queueResetStreams();
    if (seq !== openSeq || state.locked) return;
    await api.openInExternalPlayer(msg.chat_id, msg.message_id, player);
  } catch (e) {
    const notInstalled = e.status === 503 && /not installed/i.test(e.message || "");
    if (notInstalled && state.externalPlayers) {
      state.externalPlayers[player] = false;
    }
    if (seq !== openSeq || state.locked) return;
    if (fallbackToBuiltin && e.status === 503) {
      toast(`${label}: ${e.message} — opening in Built-in player`);
      openViewer(msg);
      return;
    }
    toast(`${label}: ${e.message}`);
  }
}

export function playInVlc(msg) {
  return playInExternalPlayer(msg, "vlc");
}

export function playInFrame(msg) {
  return playInExternalPlayer(msg, "frame");
}

export function playInMpv(msg) {
  return playInExternalPlayer(msg, "mpv");
}

export function playInIina(msg) {
  return playInExternalPlayer(msg, "iina");
}

function installedExternalPlayers() {
  return EXTERNAL_PLAYER_ORDER.filter((id) => !!state.externalPlayers?.[id]);
}

function updateExternalHintButtons() {
  const installed = installedExternalPlayers();
  for (const id of EXTERNAL_PLAYER_ORDER) {
    const btn = $(`#viewer-hint-${id}`);
    if (!btn) continue;
    btn.hidden = installed.length ? !installed.includes(id) : id !== "vlc";
  }
}

function externalHintTargetText() {
  const installed = installedExternalPlayers().map((id) => PLAYER_LABELS[id]);
  if (!installed.length) return "VLC";
  if (installed.length === 1) return installed[0];
  return `${installed.slice(0, -1).join(", ")} or ${installed[installed.length - 1]}`;
}

// A codec the webview can't decode (e.g. an mp4 carrying HEVC or AC3) fails the
// native <video>; reveal external-player fallback instead of a dead end.
function offerExternalFallback() {
  const hint = $("#viewer-hint");
  updateExternalHintButtons();
  $(".viewer-hint-text", hint).textContent =
    `Can't play this file in-app — open in ${externalHintTargetText()} instead.`;
  hint.hidden = false;
}

// Fully release a media element so the browser aborts its HTTP request (and the
// server-side Telethon stream) at once — detaching alone can keep it buffering.
function teardownViewerMedia() {
  const el = $("#viewer-body").querySelector("video, audio");
  if (!el) return;
  try {
    el.onerror = null;
    el.pause();
    el.removeAttribute("src");
    el.replaceChildren(); // drop <track> children
    el.load();
  } catch {
    /* element already gone */
  }
}

function openViewer(msg) {
  const hadOpen = !$("#viewer").hidden || !!viewerMsg;
  const seq = ++openSeq;
  teardownViewerMedia();
  if (hadOpen) queueResetStreams();
  viewerMsg = msg;
  viewerSubIndex = null;
  viewerDuration = null;
  viewerSeekBase = 0;
  viewerSubStart = 0;
  viewerSubEnd = 0;
  viewerSubSeq++;
  viewerSubLoadingSeq = 0;
  const body = $("#viewer-body");
  body.replaceChildren();
  $("#viewer-tracks").replaceChildren();
  $("#viewer-title").textContent = displayName(msg);
  const kind = viewerKind(msg);
  const isVideo = kind === "video" || kind === "video-transcode";
  for (const id of EXTERNAL_PLAYER_ORDER) {
    const barBtn = $(`#viewer-open-${id}`);
    if (barBtn) barBtn.hidden = !(isVideo && state.externalPlayers?.[id]);
  }
  // mkv/avi go through ffmpeg transcode in the built-in player; nudge toward an
  // external player, which streams the raw seekable file natively.
  const hint = $("#viewer-hint");
  if (kind === "video-transcode") {
    updateExternalHintButtons();
    $(".viewer-hint-text", hint).textContent =
      `For long videos, open in ${externalHintTargetText()} for more stable streaming.`;
    hint.hidden = false;
  } else {
    hint.hidden = true;
  }
  const url =
    kind === "video-transcode"
      ? api.mediaTranscodeUrl(msg.chat_id, msg.message_id, CAN_HEVC)
      : api.mediaUrl(msg.chat_id, msg.message_id);
  let el;
  if (kind === "image") {
    el = document.createElement("img");
    el.className = "viewer-image";
    el.alt = displayName(msg);
    el.onerror = () => { body.textContent = "Failed to load preview."; };
  } else if (isVideo) {
    el = document.createElement("video");
    el.className = "viewer-video";
    el.controls = true;
    el.autoplay = true;
    el.onerror = () => offerExternalFallback();
  } else if (kind === "audio") {
    el = document.createElement("audio");
    el.className = "viewer-audio";
    el.controls = true;
    el.autoplay = true;
  } else {
    el = document.createElement("iframe");
    el.className = "viewer-pdf";
    el.title = displayName(msg);
  }
  body.appendChild(el);
  $("#viewer").hidden = false;
  const waitReset = pendingReset;
  waitReset.then(() => {
    if (seq !== openSeq || viewerMsg !== msg) return;
    el.src = url;
    if (kind === "video" || kind === "video-transcode") {
      setupVideoTracks(el, msg, kind, seq);
    }
  });
}

export function closeViewer({ reset = true } = {}) {
  openSeq++;
  if (document.fullscreenElement || document.webkitFullscreenElement) {
    try {
      const res = document.exitFullscreen?.() ?? document.webkitExitFullscreen?.();
      if (res && typeof res.catch === "function") res.catch(() => {});
    } catch {
      /* ignore */
    }
  }
  if ($("#viewer").hidden && !viewerMsg) return;
  teardownViewerMedia();
  $("#viewer").hidden = true;
  $("#viewer-hint").hidden = true;
  for (const id of EXTERNAL_PLAYER_ORDER) {
    const barBtn = $(`#viewer-open-${id}`);
    if (barBtn) barBtn.hidden = true;
  }
  $("#viewer-body").replaceChildren();
  $("#viewer-tracks").replaceChildren();
  viewerMsg = null;
  viewerSubIndex = null;
  viewerDuration = null;
  viewerSeekBase = 0;
  viewerSubStart = 0;
  viewerSubEnd = 0;
  viewerSubSeq++;
  viewerSubLoadingSeq = 0;
  if (reset) {
    // Drop every server-side stream so the next open starts clean (and nothing
    // lingers to fight a VLC handoff).
    queueResetStreams();
  }
}

// Human label for an audio/subtitle track from its metadata.
function trackLabel(track, ordinal, fallback) {
  const parts = [];
  if (track.title) parts.push(track.title);
  if (track.language) parts.push(track.language.toUpperCase());
  if (!parts.length && track.codec) parts.push(track.codec);
  return parts.length ? parts.join(" · ") : `${fallback} ${ordinal}`;
}

function buildTrackSelect(labelText, options, onChange) {
  const wrapper = document.createElement("label");
  wrapper.className = "viewer-track-select";
  const span = document.createElement("span");
  span.textContent = labelText;
  const select = document.createElement("select");
  for (const opt of options) {
    const o = document.createElement("option");
    o.value = opt.value;
    o.textContent = opt.label;
    if (opt.selected) o.selected = true;
    select.appendChild(o);
  }
  select.addEventListener("change", () => onChange(select.value));
  wrapper.append(span, select);
  return wrapper;
}

// Probe the file's tracks and, when there is a choice, add Audio / Subtitles
// pickers to the viewer bar. Audio switching reloads the transcode stream with
// the chosen track; subtitles are pulled on demand as WebVTT <track>s.
async function setupVideoTracks(videoEl, msg, kind, seq) {
  let tracks;
  try {
    tracks = await api.mediaTracks(msg.chat_id, msg.message_id);
  } catch {
    return;
  }
  if (seq !== openSeq || viewerMsg !== msg) return; // viewer closed/reopened while probing
  viewerDuration = tracks.duration ?? null;
  const host = $("#viewer-tracks");
  const audio = tracks.audio || [];
  const subs = tracks.subtitle || [];

  if (audio.length > 1) {
    const options = audio.map((t, i) => ({
      value: String(t.index),
      label: trackLabel(t, i + 1, "Audio"),
      selected: t.default,
    }));
    host.appendChild(
      buildTrackSelect("Audio", options, (value) =>
        switchAudioTrack(videoEl, msg, Number(value)),
      ),
    );
  }

  if (subs.length) {
    const options = [{ value: "off", label: "Off", selected: true }];
    subs.forEach((t, i) =>
      options.push({ value: String(t.index), label: trackLabel(t, i + 1, "Subtitle") }),
    );
    host.appendChild(
      buildTrackSelect("Subtitles", options, (value) =>
        selectSubtitle(videoEl, msg, value),
      ),
    );
    videoEl.addEventListener("timeupdate", () => maybeRefreshSubtitle(videoEl, msg));
  }
}

// Reload the transcode stream with the chosen audio track, resuming near the
// current position (server seeks the source so it need not re-download from 0).
// Reloading resets the element's text tracks, so the chosen subtitle window is
// rebuilt fresh for the new stream once it is ready.
function switchAudioTrack(videoEl, msg, audioIndex) {
  const wasPlaying = !videoEl.paused;
  const seek = effectiveMediaTime(videoEl.currentTime, viewerSeekBase);
  viewerSeekBase = seek;
  const hadSub = viewerSubIndex != null;
  viewerSubSeq++;
  viewerSubLoadingSeq = 0;
  for (const t of videoEl.querySelectorAll("track")) t.remove();
  videoEl.src = api.mediaTranscodeUrl(msg.chat_id, msg.message_id, CAN_HEVC, audioIndex, seek);
  videoEl.load();
  if (hadSub) {
    const seq = openSeq;
    videoEl.addEventListener(
      "loadeddata",
      () => {
        if (seq !== openSeq || viewerMsg !== msg || viewerSubIndex == null) return;
        loadSubtitleWindow(videoEl, msg, effectiveMediaTime(videoEl.currentTime, viewerSeekBase));
      },
      { once: true },
    );
  }
  if (wasPlaying) videoEl.play().catch(() => {});
}

// Show the selected subtitle track and hide any others. Safe to call repeatedly.
function applySubtitle(videoEl) {
  for (const t of videoEl.querySelectorAll("track")) {
    if (t.track) {
      t.track.mode =
        viewerSubIndex != null && Number(t.dataset.index) === viewerSubIndex
          ? "showing"
          : "disabled";
    }
  }
}

// Fetch a bounded window of cues around ``fromTime`` and attach it as the lone
// <track>. The window keeps each request short so it finishes — the browser only
// renders a <track> once its source has fully loaded, so an open-ended subtitle
// stream never shows. A whole-file extraction would also keep a Telegram
// download busy and starve playback.
function loadSubtitleWindow(videoEl, msg, fromTime) {
  if (viewerSubIndex == null) return;
  const start = Math.max(0, fromTime - SUBTITLE_SEEK_MARGIN);
  viewerSubStart = start;
  viewerSubEnd = start + SUBTITLE_WINDOW;
  const seq = ++viewerSubSeq;
  viewerSubLoadingSeq = seq;
  for (const t of videoEl.querySelectorAll("track")) t.remove();
  const el = document.createElement("track");
  el.kind = "subtitles";
  el.label = "Subtitles";
  el.dataset.index = String(viewerSubIndex);
  el.src = api.subtitleUrl(
    msg.chat_id, msg.message_id, viewerSubIndex, start, viewerDuration, SUBTITLE_WINDOW,
  );
  // Re-assert mode once cues have loaded — setting it too early can be ignored.
  el.addEventListener(
    "load",
    () => {
      if (seq !== viewerSubSeq) {
        el.remove();
        return;
      }
      viewerSubLoadingSeq = 0;
      applySubtitle(videoEl);
    },
    { once: true },
  );
  el.addEventListener(
    "error",
    () => {
      if (seq === viewerSubSeq) viewerSubLoadingSeq = 0;
    },
    { once: true },
  );
  videoEl.appendChild(el);
  applySubtitle(videoEl);
}

// As playback advances past (or seeks out of) the loaded window, fetch the next.
function maybeRefreshSubtitle(videoEl, msg) {
  if (viewerSubIndex == null || (viewerSubLoadingSeq !== 0 && viewerSubLoadingSeq === viewerSubSeq)) {
    return;
  }
  const now = effectiveMediaTime(videoEl.currentTime, viewerSeekBase);
  if (now > viewerSubEnd - SUBTITLE_REFRESH_AHEAD || now < viewerSubStart) {
    loadSubtitleWindow(videoEl, msg, now);
  }
}

function selectSubtitle(videoEl, msg, value) {
  viewerSubIndex = value === "off" ? null : Number(value);
  viewerSubSeq++;
  viewerSubLoadingSeq = 0;
  if (viewerSubIndex == null) {
    for (const t of videoEl.querySelectorAll("track")) t.remove();
    return;
  }
  loadSubtitleWindow(videoEl, msg, effectiveMediaTime(videoEl.currentTime, viewerSeekBase));
}

/* -------- Downloads -------- */
export function download(msg) { return startDownload(msg, {}); }
export function downloadAndReveal(msg) { return startDownload(msg, { reveal: true }); }

async function startDownload(msg, action) {
  let job;
  try {
    job = await api.downloads.start(msg.chat_id, msg.message_id, msg.file_name);
  } catch (e) {
    toast(`Download failed: ${e.message}`);
    return;
  }
  notifyTransferActivity();
  const prefix = action.open ? "↗" : "⬇";
  const t = toast(`${prefix} ${displayName(msg)}`, true);
  const cancel = document.createElement("button");
  cancel.className = "toast-action toast-cancel";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", async () => {
    cancel.disabled = true;
    try {
      await api.downloads.cancel(job.id);
    } catch (e) {
      toast(`Cancel failed: ${e.message}`);
    }
  });
  t.appendChild(cancel);
  pollDownload(job.id, t, action);
}

// Sequentially download every item to the downloads folder, reusing the job
// queue + one aggregate toast. Sequential (one job at a time) keeps it to a
// single Telegram stream — no parallel downloads, so no new FloodWait risk.
export async function downloadFolderItems(msgs, folderName) {
  if (!msgs.length) {
    toast("Folder has no media to download");
    return;
  }
  const t = toast(`⬇ ${folderName}: starting…`, true);
  const label = t.querySelector(".toast-label");
  const progress = t.querySelector("progress");
  let cancelled = false;
  let currentJobId = null;
  let lastDoneJobId = null;
  const cancel = document.createElement("button");
  cancel.className = "toast-action toast-cancel";
  cancel.textContent = "Cancel";
  cancel.addEventListener("click", async () => {
    cancelled = true;
    cancel.disabled = true;
    if (currentJobId) {
      try { await api.downloads.cancel(currentJobId); } catch { /* already gone */ }
    }
  });
  t.appendChild(cancel);

  let done = 0;
  let failed = 0;
  for (let i = 0; i < msgs.length && !cancelled; i++) {
    const msg = msgs[i];
    label.textContent = `⬇ ${folderName}: ${i + 1}/${msgs.length} — ${displayName(msg)}`;
    if (progress) {
      progress.value = 0;
      progress.max = 1;
    }
    let job;
    try {
      job = await api.downloads.start(msg.chat_id, msg.message_id, msg.file_name);
    } catch {
      failed++;
      continue;
    }
    notifyTransferActivity();
    currentJobId = job.id;
    const status = await awaitJobStatus(job.id, progress);
    if (status === "done") { done++; lastDoneJobId = job.id; }
    else if (status === "cancelled") cancelled = true;
    else failed++;
  }
  currentJobId = null;
  notifyTransferActivity();
  cancel.remove();
  progress?.remove();

  const parts = [`Downloaded ${done}/${msgs.length}`];
  if (failed) parts.push(`${failed} failed`);
  if (cancelled) parts.push("canceled");
  label.textContent = `${folderName}: ${parts.join(" · ")}`;
  if (lastDoneJobId) {
    const reveal = document.createElement("button");
    reveal.className = "toast-action";
    reveal.textContent = "Show in folder";
    reveal.addEventListener("click", async () => {
      try { await api.downloads.reveal(lastDoneJobId); }
      catch (e) { toast(`Reveal failed: ${e.message}`); }
    });
    t.appendChild(reveal);
  }
  setTimeout(() => t.remove(), 10000);
}

// Poll one job to a terminal state, updating the shared progress bar.
async function awaitJobStatus(jobId, progress) {
  let pollErrors = 0;
  while (true) {
    await new Promise((r) => setTimeout(r, 600));
    let job;
    try {
      job = await api.downloads.get(jobId);
      pollErrors = 0;
    } catch {
      pollErrors++;
      if (pollErrors >= 5) return "error";
      continue;
    }
    if (progress && job.total) { progress.max = job.total; progress.value = job.received; }
    if (job.status === "done" || job.status === "error" || job.status === "cancelled") {
      return job.status;
    }
  }
}

async function pollDownload(jobId, toastEl, action) {
  const progress = toastEl.querySelector("progress");
  const label = toastEl.querySelector(".toast-label");
  const cancelBtn = toastEl.querySelector(".toast-cancel");
  while (true) {
    await new Promise((r) => setTimeout(r, 600));
    let job;
    try { job = await api.downloads.get(jobId); }
    catch (e) { label.textContent = `Error: ${e.message}`; return; }
    if (job.total) { progress.max = job.total; progress.value = job.received; }
    if (job.status === "cancelled") {
      notifyTransferActivity();
      label.textContent = "Download canceled";
      cancelBtn?.remove();
      progress?.remove();
      setTimeout(() => toastEl.remove(), 4000);
      return;
    }
    if (job.status === "done") {
      notifyTransferActivity();
      cancelBtn?.remove();
      label.textContent = "Download complete";
      const reveal = document.createElement("button");
      reveal.className = "toast-action";
      reveal.textContent = "Show in folder";
      reveal.addEventListener("click", async () => {
        try { await api.downloads.reveal(jobId); }
        catch (e) { toast(`Reveal failed: ${e.message}`); }
      });
      toastEl.appendChild(reveal);
      const path = document.createElement("div");
      path.className = "toast-path";
      path.textContent = job.dest_path;
      path.title = job.dest_path;
      toastEl.appendChild(path);
      if (action.open) {
        try {
          await api.downloads.open(jobId);
          label.textContent = "Opened in viewer";
        } catch (e) {
          label.textContent = `Open failed: ${e.message}`;
        }
      } else if (action.reveal) {
        reveal.click();
      }
      setTimeout(() => toastEl.remove(), 10000);
      return;
    }
    if (job.status === "error") {
      notifyTransferActivity();
      label.textContent = `Error: ${job.error}`;
      cancelBtn?.remove();
      progress?.remove();
      setTimeout(() => toastEl.remove(), 6000);
      return;
    }
  }
}
