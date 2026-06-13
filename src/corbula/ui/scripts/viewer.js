import { api } from "/scripts/api.js";
import { $, CAN_HEVC, toast } from "/scripts/core.js";
import { displayName } from "/scripts/content.js";

/* -------- Open / view -------- */
export function openFile(msg) {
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

let viewerMsg = null;
let viewerSubIndex = null; // selected subtitle stream index, or null = off
let viewerDuration = null; // container duration (s) from /tracks, for seek math
let viewerSubStart = 0; // media-time (s) the loaded cue window starts at
let viewerSubEnd = 0; // media-time (s) the loaded cue window runs out at
let viewerSubLoading = false; // a subtitle window fetch is in flight
const SUBTITLE_SEEK_MARGIN = 10; // load a bit before now so the active cue shows
const SUBTITLE_WINDOW = 180; // seconds of cues fetched per request
const SUBTITLE_REFRESH_AHEAD = 30; // refetch when this close to the window end

export function bindViewer() {
  $("#viewer").addEventListener("click", (ev) => {
    if (ev.target.matches("[data-viewer-dismiss]")) closeViewer();
  });
  $("#viewer-download").addEventListener("click", () => {
    if (viewerMsg) download(viewerMsg);
  });
  $("#viewer-hint-vlc").addEventListener("click", () => {
    if (viewerMsg) playInVlc(viewerMsg);
  });
  $("#viewer-hint-dismiss").addEventListener("click", () => {
    $("#viewer-hint").hidden = true;
  });
}

// Hand the raw streaming URL to VLC. VLC reads the seek-friendly /media stream
// natively (no transcode/track collapse), so streaming is more stable than the
// built-in player for long mkv/avi. Closing the built-in viewer first + awaiting
// the stream reset frees the Telegram download so the two don't contend.
export async function playInVlc(msg) {
  if (!$("#viewer").hidden) closeViewer();
  try {
    await api.resetStreams();
    await api.openInVlc(msg.chat_id, msg.message_id);
  } catch (e) {
    toast(`VLC: ${e.message}`);
  }
}

// A codec the webview can't decode (e.g. an mp4 carrying HEVC or AC3) fails the
// native <video>; reveal the VLC fallback instead of a dead end. VLC plays it
// from the same raw /media stream, so no quality/speed change to the media path.
function offerVlcFallback() {
  const hint = $("#viewer-hint");
  $(".viewer-hint-text", hint).textContent =
    "Can't play this file in-app — Open in VLC instead.";
  hint.hidden = false;
}

// Fully release a media element so the browser aborts its HTTP request (and the
// server-side Telethon stream) at once — detaching alone can keep it buffering.
function teardownViewerMedia() {
  const el = $("#viewer-body").querySelector("video, audio");
  if (!el) return;
  try {
    el.pause();
    el.removeAttribute("src");
    el.replaceChildren(); // drop <track> children
    el.load();
  } catch {
    /* element already gone */
  }
}

function openViewer(msg) {
  teardownViewerMedia();
  viewerMsg = msg;
  viewerSubIndex = null;
  viewerDuration = null;
  const body = $("#viewer-body");
  body.replaceChildren();
  $("#viewer-tracks").replaceChildren();
  $("#viewer-title").textContent = displayName(msg);
  const kind = viewerKind(msg);
  // mkv/avi go through ffmpeg transcode in the built-in player; nudge toward VLC,
  // which streams the raw seekable file more stably (best for long videos).
  const hint = $("#viewer-hint");
  if (kind === "video-transcode") {
    $(".viewer-hint-text", hint).textContent =
      "For long videos, Open in VLC for more stable streaming.";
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
  } else if (kind === "video" || kind === "video-transcode") {
    el = document.createElement("video");
    el.className = "viewer-video";
    el.controls = true;
    el.autoplay = true;
    el.onerror = () => offerVlcFallback();
    setupVideoTracks(el, msg, kind);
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
  el.src = url;
  body.appendChild(el);
  $("#viewer").hidden = false;
}

export function closeViewer() {
  teardownViewerMedia();
  $("#viewer").hidden = true;
  $("#viewer-hint").hidden = true;
  $("#viewer-body").replaceChildren();
  $("#viewer-tracks").replaceChildren();
  viewerMsg = null;
  viewerSubIndex = null;
  viewerDuration = null;
  viewerSubStart = 0;
  viewerSubEnd = 0;
  viewerSubLoading = false;
  // Drop every server-side stream so the next open starts clean (and nothing
  // lingers to fight a VLC handoff). Fire-and-forget — nothing connects yet.
  api.resetStreams().catch(() => {});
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
async function setupVideoTracks(videoEl, msg, kind) {
  let tracks;
  try {
    tracks = await api.mediaTracks(msg.chat_id, msg.message_id);
  } catch {
    return;
  }
  if (viewerMsg !== msg) return; // viewer closed/changed while probing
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
  const seek = Number.isFinite(videoEl.currentTime) ? videoEl.currentTime : 0;
  const hadSub = viewerSubIndex != null;
  for (const t of videoEl.querySelectorAll("track")) t.remove();
  videoEl.src = api.mediaTranscodeUrl(msg.chat_id, msg.message_id, CAN_HEVC, audioIndex, seek);
  videoEl.load();
  if (hadSub) {
    videoEl.addEventListener(
      "loadeddata",
      () => loadSubtitleWindow(videoEl, msg, videoEl.currentTime),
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
  viewerSubLoading = true;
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
    () => { viewerSubLoading = false; applySubtitle(videoEl); },
    { once: true },
  );
  el.addEventListener("error", () => { viewerSubLoading = false; }, { once: true });
  videoEl.appendChild(el);
  applySubtitle(videoEl);
}

// As playback advances past (or seeks out of) the loaded window, fetch the next.
function maybeRefreshSubtitle(videoEl, msg) {
  if (viewerSubIndex == null || viewerSubLoading) return;
  const now = videoEl.currentTime;
  if (now > viewerSubEnd - SUBTITLE_REFRESH_AHEAD || now < viewerSubStart) {
    loadSubtitleWindow(videoEl, msg, now);
  }
}

function selectSubtitle(videoEl, msg, value) {
  viewerSubIndex = value === "off" ? null : Number(value);
  if (viewerSubIndex == null) {
    for (const t of videoEl.querySelectorAll("track")) t.remove();
    return;
  }
  const now = Number.isFinite(videoEl.currentTime) ? videoEl.currentTime : 0;
  loadSubtitleWindow(videoEl, msg, now);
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
    let job;
    try {
      job = await api.downloads.start(msg.chat_id, msg.message_id, msg.file_name);
    } catch {
      failed++;
      continue;
    }
    currentJobId = job.id;
    const status = await awaitJobStatus(job.id, progress);
    if (status === "done") { done++; lastDoneJobId = job.id; }
    else if (status === "cancelled") cancelled = true;
    else failed++;
  }
  currentJobId = null;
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
  while (true) {
    await new Promise((r) => setTimeout(r, 600));
    let job;
    try { job = await api.downloads.get(jobId); }
    catch { return "error"; }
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
      label.textContent = "Download canceled";
      cancelBtn?.remove();
      progress?.remove();
      setTimeout(() => toastEl.remove(), 4000);
      return;
    }
    if (job.status === "done") {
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
      label.textContent = `Error: ${job.error}`;
      cancelBtn?.remove();
      progress?.remove();
      setTimeout(() => toastEl.remove(), 6000);
      return;
    }
  }
}
