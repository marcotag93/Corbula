import assert from "node:assert/strict";
import test from "node:test";
import { installMinimalDom, registerUiLoader } from "./_register.mjs";

registerUiLoader();
const { FakeElement, docListeners } = installMinimalDom();

const {
  checkForUpdates,
  closeUpdateModal,
  confirmAndInstallUpdate,
  DISMISSED_UPDATE_KEY,
  formatUpdateProgress,
  openUpdateModal,
  resetUpdateUi,
} = await import("/scripts/updates.js");
const {
  clampSidebarWidth,
  DEFAULT_VIEW,
  hasAnySelection,
  INSPECTOR_OPEN_KEY,
  isFolderDescendant,
  parseViewSize,
  SIDEBAR_COLLAPSED_KEY,
  SIDEBAR_DEFAULT_WIDTH,
  SIDEBAR_MAX_WIDTH,
  SIDEBAR_MIN_WIDTH,
  SIDEBAR_WIDTH_KEY,
  SORT_DIR_KEY,
  SORT_KEY,
  state,
  topLevelSelectedFolders,
} = await import("/scripts/core.js");
const {
  buildSnapshotIdMap,
  clearHistory,
  historySizes,
  isDefinitiveHistoryError,
  pushHistory,
  recordLinkHistory,
  redoLast,
  remapHistoryIds,
  remapSnapshot,
  undoLast,
} = await import("/scripts/history.js");
const {
  buildPlayerSelectOptions,
  canQuickLook,
  closeViewer,
  effectiveMediaTime,
  isVideoFile,
  needsTranscode,
  playInExternalPlayer,
  resolveVideoPlayer,
} = await import("/scripts/viewer.js");
const {
  AUTO_SYNC_CHANNEL_VALUE,
  FOCUS_PULL_COOLDOWN_MS,
  buildSyncChannelOptions,
  clearPrunePanel,
  formatPruneCopyText,
  initSync,
  isChannelAutoGcSupported,
  loadSyncStatus,
  maybeWarnSyncSegments,
  onAutoCreateSyncChannel,
  onDisableSyncEncryption,
  onPreparePrunePlan,
  onSaveSyncEncryption,
  pullSync,
  renderSyncIndicator,
  renderSyncModal,
  resetSyncState,
  saveSyncSettings,
  summarizeSyncIndicator,
  syncEncryptionBadge,
  syncNow,
  triggerFocusPull,
  updateSyncAutoGcControls,
} = await import("/scripts/sync.js");
const {
  brokenChannelLabel,
  buildGraphData,
  cleanupBrokenItems,
  clearContentSelection,
  computeRangeSelection,
  currentRenderSeq,
  displayName,
  filtersActive,
  foldersForSearchItem,
  formatShortDate,
  formatSortLabel,
  isFolderOpBusy,
  itemsSignature,
  makeMimeIcon,
  matchesSearchTokens,
  missingSignature,
  nextRenderSeq,
  openItemInFolder,
  paintItems,
  refreshCurrentFolder,
  refreshHomeIfOpen,
  renderView,
  resetContentSession,
  runLibrarySearch,
  runSmartView,
  runTagView,
  searchParamsFromFilters,
  selectAllVisible,
  setFolderMissing,
  sortItems,
  syncDetailsHeader,
  toggleBrokenDetails,
  toggleColumnSort,
} = await import("/scripts/content.js");
const { buildSearchJumpMenuItem, moveFoldersTo } = await import("/scripts/contextmenu.js");
const {
  applyViewMode,
  buildBreadcrumbTrail,
  cancelSearchTimer,
  handleSearchInput,
  navigate,
  renderFilterTagChips,
  renderPathbar,
  resetSearchAndFilters,
  showAbout,
  updateSaveSmartButton,
} = await import("/scripts/navigation.js");
const {
  closeSecurityModal,
  getActivePreferencesTab,
  lockApp,
  onSaveSecurity,
  openSecurityModal,
  PREF_TABS,
  selectPreferencesTab,
} = await import("/scripts/security.js");
const {
  applySidebarLayout,
  clearSidebarSelection,
  expandAncestorsOf,
  foldersSignature,
  loadFolders,
  loadTagsAndSmartViews,
  onSidebarFolderClick,
  setSidebarWidth,
  toggleFolderCollapsed,
  toggleSectionCollapsed,
  toggleSidebarCollapsed,
} = await import("/scripts/sidebar.js");
const { onLogout, refreshAuth } = await import("/scripts/auth.js");
const { CorbulaGraph, ZOOM_MAX, ZOOM_MIN } = await import("/scripts/graph.js");
const {
  formatSpeed,
  formatTransferMeta,
  refreshTransfers,
  registerUploadController,
  resetTransfers,
  summarizeTransfers,
} = await import("/scripts/transfers.js");
const {
  isAutoMountInFlight,
  loadAutoMount,
  maybeAutoMount,
  resetAutoMountSession,
  unmountDrive,
} = await import("/scripts/mount.js");
const {
  closeHealthModal,
  formatHealthCopyText,
  openHealthModal,
  summarizeHealthRows,
} = await import("/scripts/health.js");
const {
  applyInspectorLayout,
  clearInspector,
  renderInspector,
  summarizeSelectionForInspector,
  toggleInspector,
} = await import("/scripts/inspector.js");
const { handleQuickLookKey, handleEscapeKey, handleViewEnterKey } = await import("/scripts/app.js");

test("history error classification, snapshot ID remapping, and non-wedging undo stack", async () => {
  assert.equal(isDefinitiveHistoryError({ status: 404 }), true);
  assert.equal(isDefinitiveHistoryError({ status: 409 }), true);
  assert.equal(isDefinitiveHistoryError({ status: 500 }), false);
  assert.equal(isDefinitiveHistoryError(new Error("offline")), false);

  const oldSnap = {
    root_id: 10,
    folders: [
      { id: 10, parent_id: null, name: "Root", sort_order: 0, color: "#41d3da" },
      { id: 11, parent_id: 10, name: "Child", sort_order: 0, color: null },
    ],
    items: [{ folder_id: 11, chat_id: -1001, message_id: 55 }],
  };
  const newSnap = {
    root_id: 110,
    folders: [
      { id: 110, parent_id: null, name: "Root", sort_order: 0, color: "#41d3da" },
      { id: 111, parent_id: 110, name: "Child", sort_order: 0, color: null },
    ],
    items: [{ folder_id: 111, chat_id: -1001, message_id: 55 }],
  };
  const idMap = buildSnapshotIdMap(oldSnap, newSnap);
  assert.equal(idMap.get(10), 110);
  assert.equal(idMap.get(11), 111);

  const remapped = remapSnapshot(oldSnap, idMap);
  assert.equal(remapped.root_id, 110);
  assert.equal(remapped.folders[1].parent_id, 110);
  assert.equal(remapped.items[0].folder_id, 111);

  clearHistory();
  state.syncEnabled = false;
  state.view = { kind: "place", id: "downloads", title: "Downloads" };
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, method: opts?.method || "GET" });
    if (url.endsWith("/folders")) {
      return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
    }
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };

  try {
    // 1. Definitive 404 discards the wedging entry instead of re-pushing it.
    let survivedRan = false;
    pushHistory(
      "Surviving entry",
      async () => {
        survivedRan = true;
      },
      async () => {},
    );
    pushHistory(
      "Stale 404 entry",
      async () => {
        const err = new Error("Folder not found");
        err.status = 404;
        throw err;
      },
      async () => {},
    );
    assert.deepEqual(historySizes(), { undo: 2, redo: 0 });
    await undoLast();
    assert.deepEqual(historySizes(), { undo: 1, redo: 0 });
    await undoLast();
    assert.equal(survivedRan, true);
    assert.deepEqual(historySizes(), { undo: 0, redo: 1 });

    // 2. Transient 500 keeps the entry on top of the stack for retry.
    clearHistory();
    pushHistory(
      "Transient error",
      async () => {
        const err = new Error("Server busy");
        err.status = 500;
        throw err;
      },
      async () => {},
    );
    await undoLast();
    assert.deepEqual(historySizes(), { undo: 1, redo: 0 });

    // 3. remapHistoryIds rewrites folder IDs inside recordLinkHistory entries.
    clearHistory();
    calls.length = 0;
    recordLinkHistory("Add item", [{ op: "link", folderId: 11, chatId: -1001, messageId: 55 }]);
    remapHistoryIds(idMap);
    await undoLast();
    assert.ok(
      calls.some((c) => c.method === "DELETE" && c.url.includes("/folders/111/messages/-1001/55")),
      "undo used remapped folder id 111",
    );
    await redoLast();
    assert.ok(
      calls.some((c) => c.method === "POST" && c.url.includes("/folders/111/items")),
      "redo used remapped folder id 111",
    );
  } finally {
    globalThis.fetch = originalFetch;
    clearHistory();
  }
});

test("viewer helpers handle transcode detection and cumulative seek base across audio switches", () => {
  assert.equal(needsTranscode("video/x-matroska", "movie.mkv"), true);
  assert.equal(needsTranscode("application/octet-stream", "clip.avi"), true);
  assert.equal(needsTranscode("video/mp4", "clip.mp4"), false);
  assert.equal(isVideoFile("", "video.mp4"), true);
  assert.equal(isVideoFile("application/pdf", "doc.pdf"), false);

  // Initial play at 600s, first audio switch resets videoEl.currentTime to 0,
  // watch 45s more -> second switch must seek to 645s, not 45s.
  const firstSeek = effectiveMediaTime(600, 0);
  assert.equal(firstSeek, 600);
  const secondSeek = effectiveMediaTime(45, firstSeek);
  assert.equal(secondSeek, 645);
  assert.equal(effectiveMediaTime(Number.NaN, 120), 120);
  assert.equal(effectiveMediaTime(-10, 0), 0);
});

test("preferred video player selection, fallback, and serialized external launch", async () => {
  assert.equal(resolveVideoPlayer("builtin", { vlc: true, frame: true, mpv: true, iina: true }), "builtin");
  assert.equal(resolveVideoPlayer("vlc", { vlc: true, frame: false, mpv: false, iina: false }), "vlc");
  assert.equal(resolveVideoPlayer("frame", { vlc: false, frame: true, mpv: false, iina: false }), "frame");
  assert.equal(resolveVideoPlayer("mpv", { vlc: false, frame: false, mpv: true, iina: false }), "mpv");
  assert.equal(resolveVideoPlayer("iina", { vlc: false, frame: false, mpv: false, iina: true }), "iina");
  assert.equal(resolveVideoPlayer("frame", { vlc: true, frame: false, mpv: false, iina: false }), "builtin");
  assert.equal(resolveVideoPlayer("unknown", { vlc: true, frame: true, mpv: true, iina: true }), "builtin");

  const linuxOpts = buildPlayerSelectOptions("frame", { vlc: true, frame: false, mpv: true, iina: false });
  assert.equal(linuxOpts.selectedValue, "builtin");
  assert.equal(linuxOpts.effectivePlayer, "builtin");
  assert.match(linuxOpts.fallbackNotice, /Frame Player/);
  assert.deepEqual(linuxOpts.options, [
    { value: "builtin", label: "Built-in media player", disabled: false },
    { value: "vlc", label: "VLC", disabled: false },
    { value: "frame", label: "Frame Player (not installed)", disabled: true },
    { value: "mpv", label: "mpv", disabled: false },
    { value: "iina", label: "IINA (not installed)", disabled: true },
  ]);

  const readyOpts = buildPlayerSelectOptions("mpv", { vlc: true, frame: true, mpv: true, iina: true });
  assert.equal(readyOpts.selectedValue, "mpv");
  assert.equal(readyOpts.fallbackNotice, "");
  assert.equal(readyOpts.options[3].disabled, false);
  assert.equal(readyOpts.options[4].disabled, false);

  const originalFetch = globalThis.fetch;
  const calls = [];
  state.externalPlayers = { vlc: true, frame: true, mpv: true, iina: true };
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, method: opts?.method || "GET", body: opts?.body || null });
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };
  try {
    await playInExternalPlayer({ chat_id: -1001, message_id: 42, file_name: "clip.mkv" }, "mpv");
    assert.deepEqual(
      calls.map((c) => `${c.method} ${c.url}`),
      [
        "POST /api/v1/media/streams/reset",
        "POST /api/v1/media/-1001/42/external-player",
      ],
    );
    assert.equal(calls[1].body, JSON.stringify({ player: "mpv" }));

    // Cancelling via closeViewer() while resetStreams() is in flight aborts the
    // external launch without firing an extra /streams/reset.
    calls.length = 0;
    let releaseReset;
    const resetGate = new Promise((r) => {
      releaseReset = r;
    });
    globalThis.fetch = async (url, opts) => {
      calls.push({ url, method: opts?.method || "GET" });
      if (url.endsWith("/streams/reset")) await resetGate;
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    const pendingLaunch = playInExternalPlayer(
      { chat_id: -1001, message_id: 43, file_name: "clip.mp4" },
      "frame",
      { fallbackToBuiltin: true },
    );
    closeViewer(); // viewer is already hidden: cancels pending launch, no extra reset
    releaseReset();
    await pendingLaunch;
    assert.deepEqual(
      calls.map((c) => `${c.method} ${c.url}`),
      ["POST /api/v1/media/streams/reset"],
    );

    // 503 "not installed" updates availability and opens Built-in fallback, but
    // stays suppressed when locked mid-flight.
    calls.length = 0;
    state.externalPlayers = { vlc: true, frame: true };
    state.locked = false;
    globalThis.fetch = async (url, opts) => {
      calls.push({ url, method: opts?.method || "GET" });
      if (url.endsWith("/external-player")) {
        return {
          ok: false,
          status: 503,
          statusText: "Service Unavailable",
          text: async () => JSON.stringify({ detail: "Frame Player is not installed" }),
        };
      }
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    await playInExternalPlayer(
      { chat_id: -1001, message_id: 44, file_name: "clip.mp4", mime_type: "video/mp4" },
      "frame",
      { fallbackToBuiltin: true },
    );
    assert.equal(state.externalPlayers.frame, false);
    assert.equal(document.querySelector("#viewer").hidden, false);
    closeViewer({ reset: false });

    state.externalPlayers = { vlc: true, frame: true };
    globalThis.fetch = async (url) => {
      if (url.endsWith("/external-player")) {
        state.locked = true;
        return {
          ok: false,
          status: 503,
          statusText: "Service Unavailable",
          text: async () => JSON.stringify({ detail: "Frame Player is not installed" }),
        };
      }
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    await playInExternalPlayer(
      { chat_id: -1001, message_id: 45, file_name: "clip.mp4", mime_type: "video/mp4" },
      "frame",
      { fallbackToBuiltin: true },
    );
    assert.equal(document.querySelector("#viewer").hidden, true);
  } finally {
    globalThis.fetch = originalFetch;
    state.locked = false;
    state.externalPlayers = { vlc: false, frame: false };
    closeViewer({ reset: false });
  }
});

test("buildSyncChannelOptions avoids duplicating Saved Messages, offers Auto default, and preserves hidden/unknown channels", () => {
  const saved = { chat_id: 777, title: "Saved Messages" };
  const dialogs = [
    { chat_id: 777, title: "Saved Messages" },
    { chat_id: -1001, title: "Archive" },
    { chat_id: -1001, title: "Archive" },
    { chat_id: -100555, title: "Corbula Sync" },
  ];

  // Disabled sync with no configured or managed channel defaults to __auto__.
  const fresh = buildSyncChannelOptions(null, dialogs, saved, null, { syncEnabled: false });
  assert.equal(fresh.selectedValue, AUTO_SYNC_CHANNEL_VALUE);
  assert.deepEqual(fresh.options[0], {
    value: AUTO_SYNC_CHANNEL_VALUE,
    label: "Corbula Sync (Auto — private channel)",
  });
  assert.deepEqual(fresh.options[1], { value: "", label: "Saved Messages" });

  // Enabled sync on Saved Messages keeps "" selected with no synthetic __auto__ option.
  const def = buildSyncChannelOptions(null, dialogs, saved, null, { syncEnabled: true });
  assert.equal(def.selectedValue, "");
  assert.deepEqual(def.options, [
    { value: "", label: "Saved Messages" },
    { value: "-1001", label: "Archive" },
    { value: "-100555", label: "Corbula Sync" },
  ]);

  // Managed channel remains selectable (even if hidden in sidebar) and gets "(Auto)" label.
  state.hiddenChannels = new Set([-100555]);
  const managed = buildSyncChannelOptions(-100555, dialogs, saved, -100555, { syncEnabled: true });
  assert.equal(managed.selectedValue, "-100555");
  assert.deepEqual(
    managed.options.find((o) => o.value === "-100555"),
    { value: "-100555", label: "Corbula Sync (Auto)" },
  );
  // Managed channel absent from dialogs still appears with Corbula Sync (Auto).
  const managedMissing = buildSyncChannelOptions(-100777, [], saved, -100777, { syncEnabled: true });
  assert.equal(managedMissing.selectedValue, "-100777");
  assert.deepEqual(managedMissing.options.at(-1), {
    value: "-100777",
    label: "Corbula Sync (Auto)",
  });
  state.hiddenChannels = new Set();

  // Saved Messages numeric chat_id maps cleanly back to default "".
  const bySavedId = buildSyncChannelOptions(777, dialogs, saved, null, { syncEnabled: true });
  assert.equal(bySavedId.selectedValue, "");
  assert.equal(bySavedId.options.length, 3);

  // Custom configured channel missing from dialogs gets a fallback option.
  const custom = buildSyncChannelOptions(-100999, dialogs, saved, null, { syncEnabled: true });
  assert.equal(custom.selectedValue, "-100999");
  assert.deepEqual(custom.options.at(-1), { value: "-100999", label: "Channel #-100999" });
});

test("content and sidebar pure helpers track color changes and render sequence", () => {
  assert.equal(
    itemsSignature([
      { chat_id: 1, message_id: 2 },
      { chat_id: 1, message_id: 3 },
    ]),
    "1:2,1:3",
  );
  assert.equal(displayName({ file_name: "clip.mkv" }), "clip.mkv");
  assert.equal(displayName({ text: "hello" }), "hello");
  assert.equal(displayName({}), "(unnamed)");

  const base = [{ id: 1, parent_id: null, name: "A", sort_order: 0, upload_chat_id: null, color: "#41d3da" }];
  const recolored = [{ ...base[0], color: "#f7768e" }];
  assert.notEqual(foldersSignature(base), foldersSignature(recolored));

  state.filters = { kind: "", minMB: null, maxMB: null };
  assert.equal(filtersActive(), false);
  state.filters = { kind: "video", minMB: null, maxMB: null };
  assert.equal(filtersActive(), true);
  state.filters = { kind: "", minMB: null, maxMB: null };

  const prev = currentRenderSeq();
  assert.equal(nextRenderSeq(), prev + 1);
  assert.equal(currentRenderSeq(), prev + 1);
});

test("buildGraphData fetches all folder volumes via a single /folders/stats call", async () => {
  const originalFetch = globalThis.fetch;
  const urls = [];
  state.folders = [
    { id: 1, parent_id: null, name: "Movies", color: "#41d3da", upload_chat_id: -1001 },
    { id: 2, parent_id: 1, name: "Sci-Fi", color: null, upload_chat_id: null },
    { id: 3, parent_id: null, name: "Empty", color: null, upload_chat_id: null },
  ];
  state.savedMessages = null;
  state.dialogs = [{ chat_id: -1001, title: "Archive" }];
  state.hiddenChannels = new Set();

  globalThis.fetch = async (url) => {
    urls.push(url);
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () =>
        JSON.stringify({
          folders: [
            { folder_id: 1, count: 3, bytes: 2048 },
            { folder_id: 2, count: 1, bytes: 512 },
          ],
        }),
    };
  };

  try {
    const graph = await buildGraphData();
    assert.deepEqual(urls, ["/api/v1/folders/stats"]);
    const byId = Object.fromEntries(graph.nodes.map((n) => [n.id, n]));
    assert.equal(byId.f1.count, 3);
    assert.equal(byId.f1.bytes, 2048);
    assert.equal(byId.f2.count, 1);
    assert.equal(byId.f2.bytes, 512);
    assert.equal(byId.f3.count, 0);
    assert.equal(byId.f3.bytes, 0);
    assert.equal(byId.f3.sizeLabel, "empty");

    // Transient /stats error degrades gracefully to 0 volumes instead of throwing.
    urls.length = 0;
    globalThis.fetch = async (url) => {
      urls.push(url);
      throw new Error("offline");
    };
    const fallback = await buildGraphData();
    assert.deepEqual(urls, ["/api/v1/folders/stats"]);
    assert.equal(fallback.nodes.find((n) => n.id === "f1").bytes, 0);
  } finally {
    globalThis.fetch = originalFetch;
    state.folders = [];
    state.dialogs = [];
  }
});

test("CorbulaGraph hides tooltip on mouseleave and cleans up on destroy", () => {
  assert.ok(ZOOM_MIN > 0 && ZOOM_MAX > ZOOM_MIN);
  const origRaf = globalThis.requestAnimationFrame;
  const origCancelRaf = globalThis.cancelAnimationFrame;
  const origRO = globalThis.ResizeObserver;

  let disconnected = false;
  let cancelledId = null;
  globalThis.requestAnimationFrame = () => 42;
  globalThis.cancelAnimationFrame = (id) => {
    cancelledId = id;
  };
  globalThis.ResizeObserver = class {
    observe() {}
    disconnect() {
      disconnected = true;
    }
  };

  try {
    const canvas = new FakeElement("canvas");
    canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 400, height: 300 });
    canvas.getContext = () => ({
      setTransform() {},
      clearRect() {},
      save() {},
      restore() {},
      translate() {},
      scale() {},
      beginPath() {},
      moveTo() {},
      quadraticCurveTo() {},
      stroke() {},
      arc() {},
      fill() {},
      fillRect() {},
      strokeText() {},
      fillText() {},
      createRadialGradient: () => ({ addColorStop() {} }),
    });
    const tooltip = new FakeElement("div");
    tooltip.style.opacity = 1;

    const graph = new CorbulaGraph(canvas, {
      data: {
        nodes: [{ id: "f1", label: "Videos", type: "folder", color: "#41d3da", bytes: 100 }],
        links: [],
      },
      tooltip,
    });
    graph.hover = graph.nodes[0];
    graph._onLeave();
    assert.equal(graph.hover, null);
    assert.equal(tooltip.style.opacity, 0);

    graph.destroy();
    assert.equal(cancelledId, 42);
    assert.equal(disconnected, true);
  } finally {
    globalThis.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = origCancelRaf;
    globalThis.ResizeObserver = origRO;
  }
});

test("CorbulaGraph sleeps once settled, wakes on interactions/visibility, and cleans up", () => {
  const origRaf = globalThis.requestAnimationFrame;
  const origCancelRaf = globalThis.cancelAnimationFrame;
  const origRO = globalThis.ResizeObserver;

  let nextId = 1;
  const pending = new Map();
  let scheduledCount = 0;
  let drawCount = 0;
  globalThis.requestAnimationFrame = (fn) => {
    scheduledCount += 1;
    const id = nextId++;
    pending.set(id, fn);
    return id;
  };
  globalThis.cancelAnimationFrame = (id) => {
    pending.delete(id);
  };
  globalThis.ResizeObserver = class {
    observe() {}
    disconnect() {}
  };

  const drainRaf = (maxFrames = 600) => {
    let ran = 0;
    while (pending.size > 0 && ran < maxFrames) {
      const [[id, fn]] = pending.entries();
      pending.delete(id);
      fn();
      ran += 1;
    }
    return ran;
  };

  try {
    let rect = { left: 0, top: 0, width: 400, height: 300 };
    const canvas = new FakeElement("canvas");
    canvas.getBoundingClientRect = () => rect;
    canvas.getContext = () => ({
      setTransform() {},
      clearRect() {
        drawCount += 1;
      },
      save() {},
      restore() {},
      translate() {},
      scale() {},
      beginPath() {},
      moveTo() {},
      quadraticCurveTo() {},
      stroke() {},
      arc() {},
      fill() {},
      fillRect() {},
      strokeText() {},
      fillText() {},
      createRadialGradient: () => ({ addColorStop() {} }),
    });
    const tooltip = new FakeElement("div");

    const beforeVisCount = (docListeners.get("visibilitychange") || []).length;
    const graph = new CorbulaGraph(canvas, {
      data: {
        nodes: [
          { id: "f1", label: "Big", type: "folder", color: "#41d3da", bytes: 10000 },
          { id: "f2", label: "Small", type: "folder", color: "#7aa2f7", bytes: 10 },
        ],
        links: [{ source: "f1", target: "f2", kind: "nest" }],
      },
      tooltip,
    });
    assert.equal((docListeners.get("visibilitychange") || []).length, beforeVisCount + 1);

    // 1. Settles to alpha=0 and stops scheduling RAF frames.
    const settleFrames = drainRaf(600);
    assert.ok(settleFrames > 0 && settleFrames < 600, `expected bounded settle, got ${settleFrames}`);
    assert.equal(graph.alpha, 0);
    assert.equal(pending.size, 0);

    // 2. setZoom wakes for a single repaint frame without reheating physics;
    //    redundant same-value or clamped setZoom stays asleep.
    const drawsBeforeZoom = drawCount;
    graph.setZoom(1.5);
    assert.equal(pending.size, 1);
    assert.equal(drainRaf(10), 1);
    assert.equal(drawCount, drawsBeforeZoom + 1);
    assert.equal(graph.alpha, 0);
    assert.equal(pending.size, 0);

    graph.setZoom(1.5);
    assert.equal(pending.size, 0);
    graph.setZoom(ZOOM_MAX);
    assert.equal(drainRaf(10), 1);
    graph.setZoom(ZOOM_MAX + 5);
    assert.equal(pending.size, 0);
    graph.setZoom(1.5);
    assert.equal(drainRaf(10), 1);

    // 2b. Unchanged resize() (e.g. initial ResizeObserver fire) does not reheat or wake.
    graph.resize();
    assert.equal(graph.alpha, 0);
    assert.equal(pending.size, 0);

    // 2c. Real viewport resize (e.g. sidebar collapse/resize) repaints in 1 frame
    //     without reheating physics (alpha stays 0 and graph sleeps right back).
    const drawsBeforeResize = drawCount;
    rect = { left: 0, top: 0, width: 520, height: 300 };
    graph.resize();
    assert.equal(graph.alpha, 0);
    assert.equal(pending.size, 1);
    assert.equal(drainRaf(10), 1);
    assert.equal(drawCount, drawsBeforeResize + 1);
    assert.equal(pending.size, 0);
    rect = { left: 0, top: 0, width: 400, height: 300 };
    graph.resize();
    assert.equal(drainRaf(10), 1);
    assert.equal(pending.size, 0);

    // 3. Hovering a small node wakes to animate label fade-in, then sleeps;
    //    panning/real resize keep tooltip positioned; mouseleave fades out.
    const small = graph.byId.f2;
    assert.equal(small.big, false);
    assert.equal(small.la, 0);
    graph._move({
      clientX: small.x * graph.zoom + graph.W / 2 + graph.panX,
      clientY: small.y * graph.zoom + graph.H / 2 + graph.panY,
    });
    assert.equal(graph.hover, small);
    const fadeInFrames = drainRaf(100);
    assert.ok(fadeInFrames > 1 && fadeInFrames < 100);
    assert.equal(small.la, 1);
    assert.equal(pending.size, 0);

    const tipLeftBeforePan = tooltip.style.left;
    graph._mdown({ button: 2, clientX: 100, clientY: 100, preventDefault() {} });
    graph._move({ clientX: 140, clientY: 120 });
    assert.notEqual(tooltip.style.left, tipLeftBeforePan);
    graph._mup();
    drainRaf(10);

    graph._onLeave();
    const fadeOutFrames = drainRaf(100);
    assert.ok(fadeOutFrames > 1 && fadeOutFrames < 100);
    assert.equal(small.la, 0);
    assert.equal(pending.size, 0);

    // 4. Hidden document (tray) pauses active RAF; becoming visible resumes and settles.
    graph.reheat();
    assert.equal(pending.size, 1);
    document.hidden = true;
    for (const fn of docListeners.get("visibilitychange") || []) fn();
    assert.equal(pending.size, 0);

    document.hidden = false;
    for (const fn of docListeners.get("visibilitychange") || []) fn();
    assert.equal(pending.size, 1);
    assert.ok(drainRaf(600) < 600);
    assert.equal(pending.size, 0);

    // 5. 0x0 resize (e.g. Lock screen hiding #app-shell) pauses RAF without scheduling;
    //    constructing at 0x0 also skips initial draw until resized non-zero.
    graph.reheat();
    assert.equal(pending.size, 1);
    rect = { left: 0, top: 0, width: 0, height: 0 };
    graph.resize();
    assert.equal(pending.size, 0);

    const drawsBeforeHiddenGraph = drawCount;
    const hiddenGraph = new CorbulaGraph(canvas, {
      data: {
        nodes: [{ id: "h1", label: "Hidden", type: "folder", color: "#41d3da", bytes: 100 }],
        links: [],
      },
    });
    assert.equal(drawCount, drawsBeforeHiddenGraph);
    assert.equal(pending.size, 0);
    hiddenGraph.destroy();

    // 6. destroy removes visibilitychange listener and prevents future wake-ups.
    rect = { left: 0, top: 0, width: 400, height: 300 };
    graph.destroy();
    assert.equal((docListeners.get("visibilitychange") || []).length, beforeVisCount);
    const scheduledAtDestroy = scheduledCount;
    graph.reheat();
    graph.setZoom(1.2);
    graph.resize();
    assert.equal(scheduledCount, scheduledAtDestroy);
  } finally {
    document.hidden = false;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = origCancelRaf;
    globalThis.ResizeObserver = origRO;
  }
});

test("F-01 whole-library search forwards facets on empty query and wires Show in folder", async () => {
  assert.deepEqual(searchParamsFromFilters({ kind: "video", minMB: 500, maxMB: null }), {
    kind: "video",
    minSize: 500 * 1024 * 1024,
    maxSize: null,
  });
  assert.deepEqual(searchParamsFromFilters({ kind: "", minMB: 0, maxMB: Number.NaN }), {
    kind: "",
    minSize: 0,
    maxSize: null,
  });

  const originalFetch = globalThis.fetch;
  const urls = [];
  state.folders = [
    { id: 1, parent_id: null, name: "Cinema", color: "#41d3da", sort_order: 0 },
    { id: 2, parent_id: null, name: "Favorites", color: "#f7768e", sort_order: 1 },
    { id: 3, parent_id: null, name: "Archive", color: "#9ece6a", sort_order: 2 },
  ];
  state.view = { kind: "place", id: "search", title: "Search" };
  state.search = "";
  state.filters = { kind: "video", minMB: 500, maxMB: null };

  const hit1 = {
    message: {
      chat_id: -1001,
      message_id: 10,
      file_name: "dune.mkv",
      mime_type: "video/x-matroska",
      size: 600 * 1024 * 1024,
      date_iso: "2026-02-01",
      has_thumb: false,
    },
    folder_ids: [1, 999, 1], // unknown 999 and duplicate 1 should be filtered
  };
  const hit2 = {
    message: {
      chat_id: -1001,
      message_id: 11,
      file_name: "clip.mp4",
      mime_type: "video/mp4",
      size: 700 * 1024 * 1024,
      date_iso: "2026-01-01",
      has_thumb: false,
    },
    folder_ids: [1, 2, 3],
  };

  globalThis.fetch = async (url) => {
    urls.push(url);
    if (url.startsWith("/api/v1/folders/search")) {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ items: [hit1, hit2] }),
      };
    }
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify({ folder_id: 1, items: [hit1.message], missing: [] }),
    };
  };

  try {
    await runLibrarySearch();
    assert.deepEqual(urls, [
      `/api/v1/folders/search?kind=video&min_size=${500 * 1024 * 1024}&limit=200`,
    ]);
    assert.equal(state.items.length, 2);

    // Deduplicated and resolved against live folders.
    assert.deepEqual(
      foldersForSearchItem(hit1.message).map((f) => f.id),
      [1],
    );
    assert.deepEqual(
      foldersForSearchItem(hit2.message).map((f) => f.id),
      [1, 2, 3],
    );

    // Context-menu helper emits a direct item for 1 folder and a submenu for multiple.
    const singleMenu = buildSearchJumpMenuItem(hit1.message);
    assert.equal(singleMenu.label, "Show in “Cinema”");
    const multiMenu = buildSearchJumpMenuItem(hit2.message);
    assert.equal(multiMenu.label, "Show in folder");
    assert.deepEqual(
      multiMenu.submenu().map((entry) => entry.label),
      ["Cinema", "Favorites", "Archive"],
    );

    // Rendered search cards carry clickable folder jump pills (+1 overflow for 3rd folder).
    const viewChildren = document.querySelector("#view").children;
    assert.equal(viewChildren.length, 1); // DocumentFragment appended into FakeElement
    const cards = viewChildren[0].children;
    assert.equal(cards.length, 2);
    assert.equal(cards[0].classList.contains("has-folders"), true);
    const meta1 = cards[0].children[1];
    const pills1 = meta1.children[2].children;
    assert.equal(pills1.length, 1);
    const meta2 = cards[1].children[1];
    const pills2 = meta2.children[2].children;
    assert.equal(pills2.length, 3);
    assert.equal(pills2[2].textContent, "+1");

    // Jumping to a folder navigates cleanly and sets pendingReveal for the item.
    openItemInFolder(state.folders[0], hit1.message);
    assert.deepEqual(state.view, { kind: "folder", id: 1, title: "Cinema" });

    // Stale search responses are dropped when filters change mid-flight.
    state.view = { kind: "place", id: "search", title: "Search" };
    state.search = "";
    state.filters = { kind: "video", minMB: null, maxMB: null };
    state.items = [];
    let releaseSlow;
    const gate = new Promise((r) => {
      releaseSlow = r;
    });
    globalThis.fetch = async () => {
      await gate;
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ items: [hit1] }),
      };
    };
    const pending = runLibrarySearch();
    state.filters = { kind: "audio", minMB: null, maxMB: null };
    releaseSlow();
    await pending;
    assert.equal(state.items.length, 0);
  } finally {
    globalThis.fetch = originalFetch;
    state.folders = [];
    state.items = [];
    state.search = "";
    state.filters = { kind: "", minMB: null, maxMB: null };
    state.searchFolders.clear();
    state.pendingReveal = null;
  }
});

test("F-02 broken links banner, details inspector, undoable cleanup, and folder refresh", async () => {
  assert.equal(
    missingSignature([
      { id: 1, chat_id: -1001, message_id: 7 },
      { id: 2, chat_id: -1001, message_id: 8 },
    ]),
    "1:-1001:7,2:-1001:8",
  );

  const originalFetch = globalThis.fetch;
  const calls = [];
  state.savedMessages = { chat_id: 777, title: "Saved Messages" };
  state.dialogs = [{ chat_id: -1001, title: "Movies" }];
  assert.equal(brokenChannelLabel(777), "Saved Messages");
  assert.equal(brokenChannelLabel(-1001), "Movies");
  assert.equal(brokenChannelLabel(-1009), "Channel #-1009");

  const missingRows = [
    { id: 10, folder_id: 5, chat_id: -1001, message_id: 401 },
    { id: 11, folder_id: 5, chat_id: 777, message_id: 402 },
  ];
  let liveMissing = [...missingRows];
  state.view = { kind: "folder", id: 5, title: "Watchlist" };
  state.folders = [{ id: 5, parent_id: null, name: "Watchlist", sort_order: 0 }];
  clearHistory();

  globalThis.fetch = async (url, opts) => {
    const method = opts?.method || "GET";
    calls.push(`${method} ${url}`);
    if (method === "GET" && url === "/api/v1/folders") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify(state.folders),
      };
    }
    if (method === "GET" && url.startsWith("/api/v1/folders/5")) {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ folder_id: 5, items: [], missing: liveMissing }),
      };
    }
    if (method === "POST" && url === "/api/v1/folders/items/bulk-unlink") {
      const body = JSON.parse(opts.body);
      const affected = [];
      for (const ref of body.items || []) {
        const hit = liveMissing.some(
          (i) => i.chat_id === ref.chat_id && i.message_id === ref.message_id,
        );
        if (hit) affected.push(ref);
      }
      liveMissing = liveMissing.filter(
        (i) => !affected.some((a) => a.chat_id === i.chat_id && a.message_id === i.message_id),
      );
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ folder_id: body.folder_id, affected, count: affected.length }),
      };
    }
    if (method === "POST" && url === "/api/v1/folders/items/bulk-link") {
      const body = JSON.parse(opts.body);
      const affected = [];
      for (const ref of body.items || []) {
        liveMissing.push({
          id: 99,
          folder_id: body.folder_id,
          chat_id: ref.chat_id,
          message_id: ref.message_id,
        });
        affected.push(ref);
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ folder_id: body.folder_id, affected, count: affected.length }),
      };
    }
    if (method === "DELETE" && url.includes("/folders/5/messages/")) {
      const parts = url.split("/");
      const chatId = Number(parts.at(-2));
      const msgId = Number(parts.at(-1));
      liveMissing = liveMissing.filter((i) => !(i.chat_id === chatId && i.message_id === msgId));
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    }
    if (method === "POST" && url === "/api/v1/folders/5/items") {
      const body = JSON.parse(opts.body);
      liveMissing.push({ id: 99, folder_id: 5, chat_id: body.chat_id, message_id: body.message_id });
      return {
        ok: true,
        status: 201,
        statusText: "Created",
        text: async () =>
          JSON.stringify({ id: 99, folder_id: 5, chat_id: body.chat_id, message_id: body.message_id }),
      };
    }
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };

  try {
    // 1. Opening a folder with missing bookmarks shows the banner and details inspector.
    await renderView();
    assert.equal(document.querySelector("#broken-banner").hidden, false);
    assert.match(document.querySelector("#broken-banner-text").textContent, /^2 bookmarks/);
    assert.equal(state.missingItems.length, 2);

    toggleBrokenDetails();
    const detailsEl = document.querySelector("#broken-details");
    assert.equal(detailsEl.hidden, false);
    const detailRows = detailsEl.children[0].children;
    assert.equal(detailRows.length, 2);
    assert.equal(detailRows[0].children[0].textContent, "Movies");
    assert.equal(detailRows[0].children[1].textContent, "msg #401");
    assert.equal(detailRows[1].children[0].textContent, "Saved Messages");

    // 2. Cleanup unlinks all broken refs atomically, hides banner, and pushes an undoable entry.
    await cleanupBrokenItems();
    assert.equal(state.missingItems.length, 0);
    assert.equal(document.querySelector("#broken-banner").hidden, true);
    assert.equal(document.querySelector("#broken-details").hidden, true);
    assert.deepEqual(historySizes(), { undo: 1, redo: 0 });
    assert.ok(calls.includes("POST /api/v1/folders/items/bulk-unlink"));

    // 3. Undo re-links both items atomically and restores the broken banner on re-render.
    await undoLast();
    assert.ok(calls.includes("POST /api/v1/folders/items/bulk-link"));
    assert.equal(state.missingItems.length, 2);
    assert.equal(document.querySelector("#broken-banner").hidden, false);

    // 4. Redo cleans them up again.
    await redoLast();
    assert.equal(state.missingItems.length, 0);
    assert.equal(document.querySelector("#broken-banner").hidden, true);

    // 5. Refresh triggers ?refresh=true against Telegram and surfaces newly missing bookmarks.
    liveMissing = [{ id: 12, folder_id: 5, chat_id: -1001, message_id: 500 }];
    calls.length = 0;
    await refreshCurrentFolder();
    assert.deepEqual(calls, ["GET /api/v1/folders/5?refresh=true"]);
    assert.equal(state.missingItems.length, 1);
    assert.equal(document.querySelector("#broken-banner").hidden, false);
    assert.match(document.querySelector("#broken-banner-text").textContent, /^1 bookmark /);

    // 6. Refresh failure leaves existing items/missing untouched (no false broken flags).
    globalThis.fetch = async () => {
      throw new Error("Network down");
    };
    await refreshCurrentFolder();
    assert.equal(state.missingItems.length, 1);
    assert.equal(document.querySelector("#broken-banner").hidden, false);

    // 7. Single-item cleanup treats 404 as already removed; bulk cleanup preserves items on 423.
    state.missingItems = [
      { id: 20, folder_id: 5, chat_id: -1001, message_id: 601 },
      { id: 21, folder_id: 5, chat_id: -1001, message_id: 602 },
    ];
    calls.length = 0;
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url.endsWith("/601")) {
        return {
          ok: false,
          status: 404,
          statusText: "Not Found",
          text: async () => JSON.stringify({ detail: "Item not found in folder" }),
        };
      }
      return {
        ok: false,
        status: 423,
        statusText: "Locked",
        text: async () => JSON.stringify({ detail: "App is locked" }),
      };
    };
    await cleanupBrokenItems([state.missingItems[0]]);
    assert.deepEqual(calls, ["DELETE /api/v1/folders/5/messages/-1001/601"]);
    assert.deepEqual(
      state.missingItems.map((i) => i.message_id),
      [602],
    );
    calls.length = 0;
    await cleanupBrokenItems();
    assert.deepEqual(calls, ["DELETE /api/v1/folders/5/messages/-1001/602"]);
    assert.deepEqual(
      state.missingItems.map((i) => i.message_id),
      [602],
    );
  } finally {
    globalThis.fetch = originalFetch;
    clearHistory();
    state.missingItems = [];
    state.missingSig = "";
    state.folders = [];
    state.dialogs = [];
    state.savedMessages = null;
  }
});

test("top-right search switches from Home and folders to whole-library Search and matches folders", async () => {
  assert.equal(matchesSearchTokens("Dune.Part.Two.2024.mkv", "dune 2024"), true);
  assert.equal(matchesSearchTokens("Caffè_2025.pdf", "caffe 2025"), true);
  assert.equal(matchesSearchTokens("Dune.Part.Two.2024.mkv", "dune 2026"), false);

  const originalFetch = globalThis.fetch;
  const urls = [];
  state.folders = [
    { id: 1, parent_id: null, name: "Cinema", color: "#41d3da", sort_order: 0 },
    { id: 2, parent_id: 1, name: "Sci-Fi", color: "#7aa2f7", sort_order: 0 },
    { id: 3, parent_id: null, name: "Caffè", color: "#9ece6a", sort_order: 1 },
  ];
  state.history = [];
  state.forward = [];
  state.filters = { kind: "", minMB: null, maxMB: null };

  const hit = {
    message: {
      chat_id: -1001,
      message_id: 77,
      file_name: "Dune.Part.Two.2024.mkv",
      mime_type: "video/x-matroska",
      size: 1000,
      date_iso: "2026-01-01",
      has_thumb: false,
    },
    folder_ids: [2],
  };

  globalThis.fetch = async (url) => {
    urls.push(url);
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify({ items: [hit] }),
    };
  };

  try {
    // 1. Typing in #search on Home transitions to whole-library Search and runs the query.
    state.view = { kind: "place", id: "home", title: "Home" };
    handleSearchInput("dune 2024", { immediate: true });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(state.view, { kind: "place", id: "search", title: "Search" });
    assert.deepEqual(state.history.at(-1), { kind: "place", id: "home", title: "Home" });
    assert.equal(state.search, "dune 2024");
    assert.deepEqual(urls, ["/api/v1/folders/search?q=dune+2024&limit=200"]);

    // 2. Typing in #search from a virtual folder searches across all virtual folders
    //    and renders matching folder tiles (by ancestor path / accent-insensitive) alongside files.
    urls.length = 0;
    state.view = { kind: "folder", id: 3, title: "Caffè" };
    handleSearchInput("cinema sci-fi", { immediate: true });
    await new Promise((r) => setTimeout(r, 0));
    assert.deepEqual(state.view, { kind: "place", id: "search", title: "Search" });
    assert.deepEqual(state.history.at(-1), { kind: "folder", id: 3, title: "Caffè" });
    assert.deepEqual(urls, ["/api/v1/folders/search?q=cinema+sci-fi&limit=200"]);
    const renderedCards = document.querySelector("#view").children[0].children;
    // Sci-Fi folder tile + matching media item tile.
    assert.equal(renderedCards.length, 2);
    assert.equal(renderedCards[0].dataset.folderId, 2);
    assert.equal(renderedCards[1].dataset.messageId, 77);

    // 3. Searching inside a channel stays in that channel (server-side channel search).
    urls.length = 0;
    state.view = { kind: "chat", id: -1001, title: "Movies" };
    globalThis.fetch = async (url) => {
      urls.push(url);
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ items: [], next_offset_id: 0 }),
      };
    };
    handleSearchInput("matrix", { immediate: true });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(state.view.kind, "chat");
    assert.ok(urls[0].startsWith("/api/v1/chats/-1001/messages?"));

    // 4. Repainting (e.g. clicking Sort) on an empty Search view preserves the Search prompt.
    state.view = { kind: "place", id: "search", title: "Search" };
    state.search = "";
    state.filters = { kind: "", minMB: null, maxMB: null };
    state.items = [];
    paintItems();
    assert.equal(document.querySelector("#empty .empty-title").textContent, "Search your library");

    // 5. lockApp cancels pending debounced search and invalidates renderSeq.
    urls.length = 0;
    state.passcodeSet = true;
    state.locked = false;
    state.view = { kind: "place", id: "search", title: "Search" };
    const seqBeforeLock = currentRenderSeq();
    handleSearchInput("secret"); // arms 90ms debounce timer
    lockApp();
    assert.ok(currentRenderSeq() > seqBeforeLock);
    await new Promise((r) => setTimeout(r, 120));
    assert.ok(!urls.some((u) => u.includes("/folders/search")));

    // 6. resetSearchAndFilters clears both in-memory state and DOM inputs.
    document.querySelector("#search").value = "secret";
    document.querySelector("#filter-min").value = "50";
    state.search = "secret";
    state.filters = { kind: "video", minMB: 50, maxMB: null };
    resetSearchAndFilters();
    assert.equal(state.search, "");
    assert.equal(document.querySelector("#search").value, "");
    assert.equal(document.querySelector("#filter-min").value, "");
    assert.equal(filtersActive(), false);
  } finally {
    cancelSearchTimer();
    globalThis.fetch = originalFetch;
    state.passcodeSet = false;
    state.locked = false;
    state.folders = [];
    state.items = [];
    state.history = [];
    state.forward = [];
    state.search = "";
    state.filters = { kind: "", minMB: null, maxMB: null };
    state.searchFolders.clear();
  }
});

test("F-02 cleanup races: renderSeq bump, cross-folder re-enable, logout abort, and refresh selection clear", async () => {
  const originalFetch = globalThis.fetch;
  clearHistory();
  state.locked = false;
  state.folders = [
    { id: 5, parent_id: null, name: "Watchlist", sort_order: 0 },
    { id: 6, parent_id: null, name: "Archive", sort_order: 1 },
  ];
  state.view = { kind: "folder", id: 5, title: "Watchlist" };
  setFolderMissing([{ id: 1, folder_id: 5, chat_id: -1001, message_id: 10 }]);

  try {
    // 1. Navigating to another folder mid-cleanup still re-enables its cleanup button on finish.
    let releaseFirst;
    const gate = new Promise((r) => {
      releaseFirst = r;
    });
    globalThis.fetch = async () => {
      await gate;
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    const cleanupPromise = cleanupBrokenItems();
    assert.equal(isFolderOpBusy(), true);
    state.view = { kind: "folder", id: 6, title: "Archive" };
    nextRenderSeq();
    setFolderMissing([{ id: 2, folder_id: 6, chat_id: -1001, message_id: 20 }]);
    assert.equal(document.querySelector("#broken-cleanup").disabled, true);
    releaseFirst();
    await cleanupPromise;
    assert.equal(isFolderOpBusy(), false);
    assert.equal(document.querySelector("#broken-cleanup").disabled, false);

    // 2. Successful cleanup in-place bumps renderSeq so a racing mount auto-refresh is discarded.
    clearHistory();
    state.view = { kind: "folder", id: 6, title: "Archive" };
    const seqBefore = currentRenderSeq();
    globalThis.fetch = async () => ({
      ok: true,
      status: 204,
      statusText: "No Content",
      text: async () => "",
    });
    await cleanupBrokenItems();
    assert.ok(currentRenderSeq() > seqBefore);

    // 3. Logout mid-cleanup aborts remaining deletes and never pushes stale undo history.
    clearHistory();
    state.view = { kind: "folder", id: 5, title: "Watchlist" };
    setFolderMissing([
      { id: 3, folder_id: 5, chat_id: -1001, message_id: 30 },
      { id: 4, folder_id: 5, chat_id: -1001, message_id: 31 },
    ]);
    const deleted = [];
    globalThis.fetch = async (url) => {
      deleted.push(url);
      resetContentSession(); // simulate onLogout() during first DELETE
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    await cleanupBrokenItems();
    assert.equal(deleted.length, 1);
    assert.deepEqual(historySizes(), { undo: 0, redo: 0 });

    // 4. refreshCurrentFolder clears stale selection keys.
    state.view = { kind: "folder", id: 5, title: "Watchlist" };
    state.selection.add("-1001:999");
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify({ folder_id: 5, items: [], missing: [] }),
    });
    await refreshCurrentFolder();
    assert.equal(state.selection.size, 0);
  } finally {
    globalThis.fetch = originalFetch;
    clearHistory();
    state.selection.clear();
    state.missingItems = [];
    state.missingSig = "";
    state.folders = [];
  }
});

test("F-03 transfer queue formatting, popover rendering, cancellation, and unmount guard", async () => {
  assert.equal(formatSpeed(0), "");
  assert.equal(formatSpeed(2 * 1024 * 1024), "2.0 MB/s");
  assert.equal(
    formatTransferMeta({
      status: "running",
      transferred: 512 * 1024,
      total: 1024 * 1024,
      speed_bps: 256 * 1024,
    }),
    "50% · 512 KB / 1.0 MB · 256 KB/s",
  );
  assert.equal(formatTransferMeta({ status: "queued", total: 2048 }), "Queued · 2.0 KB");
  assert.equal(formatTransferMeta({ status: "error", error: "FloodWait" }), "Error: FloodWait");

  assert.deepEqual(
    summarizeTransfers(
      [
        { direction: "upload", status: "running", speed_bps: 1024 * 1024 },
        { direction: "download", status: "queued", speed_bps: 0 },
      ],
      2,
    ),
    { active: true, label: "⇅ 2 active · 1.0 MB/s" },
  );
  assert.deepEqual(summarizeTransfers([], 0), { active: false, label: "Transfers" });

  const originalFetch = globalThis.fetch;
  const calls = [];
  let aborted = false;
  registerUploadController("up-1", { abort: () => { aborted = true; } });
  state.locked = false;

  const payload = {
    items: [
      {
        id: "up-1",
        direction: "upload",
        source: "mount",
        name: "clip.mkv",
        status: "running",
        transferred: 500,
        total: 1000,
        speed_bps: 1024,
        folder_id: 2,
      },
      {
        id: "dl-1",
        direction: "download",
        source: "gui",
        name: "photo.jpg",
        status: "done",
        transferred: 2048,
        total: 2048,
        speed_bps: 0,
        dest_path: "/downloads/photo.jpg",
      },
    ],
    active_count: 1,
    mount_uploads_active: 1,
  };

  globalThis.fetch = async (url, opts) => {
    const method = opts?.method || "GET";
    calls.push(`${method} ${url}`);
    if (method === "GET" && url === "/api/v1/downloads/transfers") {
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(payload) };
    }
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };

  try {
    await refreshTransfers();
    assert.equal(document.querySelector("#transfers-btn").classList.contains("active"), true);
    assert.match(document.querySelector("#transfers-label").textContent, /^↑ 1 active/);
    assert.equal(document.querySelector("#transfers-clear").hidden, false);

    // Mounted drive with active upload triggers confirmation modal instead of immediate unmount.
    document.querySelector("#modal-root").hidden = true;
    await unmountDrive();
    assert.equal(document.querySelector("#modal-root").hidden, false);
    assert.equal(document.querySelector("#modal-title").textContent, "Uploads in progress");
    assert.equal(calls.includes("DELETE /api/v1/mount"), false);

    // Locked state skips unmountDrive without calling backend or opening modal.
    document.querySelector("#modal-root").hidden = true;
    const callsBeforeLock = calls.length;
    state.locked = true;
    await unmountDrive();
    assert.equal(calls.length, callsBeforeLock);
    assert.equal(document.querySelector("#modal-root").hidden, true);
    state.locked = false;

    // Reset aborts registered controllers and clears UI state.
    resetTransfers();
    assert.equal(aborted, true);
    assert.equal(document.querySelector("#transfers-label").textContent, "Transfers");

    // Coalescing: a refresh triggered mid-flight queues a follow-up fetch instead of dropping.
    let releaseFirst;
    const gate = new Promise((r) => { releaseFirst = r; });
    let fetchCount = 0;
    globalThis.fetch = async () => {
      fetchCount++;
      if (fetchCount === 1) {
        await gate;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ items: [], active_count: 0, mount_uploads_active: 0 }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ items: [payload.items[1]], active_count: 0, mount_uploads_active: 0 }),
      };
    };
    const first = refreshTransfers();
    const second = refreshTransfers();
    assert.equal(await second, null);
    releaseFirst();
    await first;
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(fetchCount, 2);
    assert.equal(document.querySelector("#transfers-label").textContent, "Transfers (1)");
  } finally {
    resetTransfers();
    globalThis.fetch = originalFetch;
    document.querySelector("#modal-root").hidden = true;
  }
});

test("F-04 sync encryption badge, passphrase validation, and safe prune panel", async () => {
  assert.deepEqual(syncEncryptionBadge(null), { text: "Off", on: false, warn: false });
  assert.deepEqual(syncEncryptionBadge({ encrypted: true, has_passphrase: false }), {
    text: "Key missing",
    on: false,
    warn: true,
  });
  assert.deepEqual(syncEncryptionBadge({ encrypted: true, has_passphrase: true }), {
    text: "AES-256-GCM",
    on: true,
    warn: false,
  });

  const samplePlan = {
    chat_id: null,
    checkpoint: { message_id: 4812, file_name: ".corbula-sync-e000001-cp.json" },
    prunable: [
      { message_id: 100, file_name: ".corbula-sync-e000001-a.json" },
      { message_id: 200, file_name: ".corbula-sync-e000001-b.json" },
    ],
    total_segments: 3,
    prunable_count: 2,
    encrypted: true,
  };
  const copyText = formatPruneCopyText(samplePlan, "Saved Messages");
  assert.match(copyText, /KEEP checkpoint: \.corbula-sync-e000001-cp\.json \(msg #4812\)/);
  assert.match(copyText, /- \.corbula-sync-e000001-a\.json \(msg #100\)/);

  const originalFetch = globalThis.fetch;
  const calls = [];
  state.syncEnabled = true;
  state.syncStatus = {
    enabled: true,
    device_id: "d1",
    device_name: "PC",
    epoch: 1,
    high_watermark: 10,
    pending_ops: 0,
    last_synced_at: null,
    chat_id: null,
    warn_threshold: 100,
    encrypted: false,
    has_passphrase: false,
  };

  globalThis.fetch = async (url, opts) => {
    const method = opts?.method || "GET";
    calls.push(`${method} ${url}`);
    if (method === "PUT" && url === "/api/v1/sync/encryption") {
      state.syncStatus = { ...state.syncStatus, encrypted: true, has_passphrase: true };
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify(state.syncStatus),
      };
    }
    if (method === "DELETE" && url === "/api/v1/sync/encryption") {
      state.syncStatus = { ...state.syncStatus, encrypted: false, has_passphrase: false };
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify(state.syncStatus),
      };
    }
    if (method === "POST" && url === "/api/v1/sync/prune-plan") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify(samplePlan),
      };
    }
    if (method === "POST" && url === "/api/v1/sync/pull") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ok: true, applied: 0, segments: 0, epoch: 1, changed: false }),
      };
    }
    if (method === "GET" && url === "/api/v1/folders") {
      return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
    }
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify(state.syncStatus),
    };
  };

  try {
    renderSyncModal();
    assert.equal(document.querySelector("#sec-sync-enc-status").textContent, "Off");
    assert.equal(document.querySelector("#sec-sync-enc-disable").hidden, true);

    // Mismatched passphrases fail client-side without calling backend.
    document.querySelector("#sec-sync-passphrase").value = "correct-horse";
    document.querySelector("#sec-sync-passphrase-confirm").value = "other-horse";
    await onSaveSyncEncryption();
    assert.equal(calls.length, 0);
    assert.equal(document.querySelector("#sec-error").hidden, false);

    // Matching passphrase enables encryption, refreshes sidebar folders, and clears inputs.
    document.querySelector("#sec-sync-passphrase-confirm").value = "correct-horse";
    await onSaveSyncEncryption();
    assert.ok(calls.includes("PUT /api/v1/sync/encryption"));
    assert.ok(calls.includes("GET /api/v1/folders"));
    assert.equal(document.querySelector("#sec-sync-enc-status").textContent, "AES-256-GCM");
    assert.equal(document.querySelector("#sec-sync-enc-disable").hidden, false);
    assert.equal(document.querySelector("#sec-sync-passphrase").value, "");

    // Prepare safe prune displays the checkpoint, prunable list, and refreshes folders.
    const folderCallsBeforePrune = calls.filter((c) => c === "GET /api/v1/folders").length;
    await onPreparePrunePlan();
    const panel = document.querySelector("#sec-sync-prune-panel");
    assert.equal(panel.hidden, false);
    assert.ok(panel.children.length >= 3);
    assert.ok(calls.filter((c) => c === "GET /api/v1/folders").length > folderCallsBeforePrune);

    // Disable encryption reverts status badge.
    await onDisableSyncEncryption();
    assert.ok(calls.includes("DELETE /api/v1/sync/encryption"));
    assert.equal(document.querySelector("#sec-sync-enc-status").textContent, "Off");
  } finally {
    clearPrunePanel();
    globalThis.fetch = originalFetch;
    state.syncEnabled = false;
    state.syncStatus = null;
  }
});

test("F-05 live sync status indicator states and cooldown-gated focus pull", async () => {
  assert.equal(summarizeSyncIndicator(null).visible, false);
  assert.equal(summarizeSyncIndicator({ enabled: false }).visible, false);
  assert.deepEqual(
    summarizeSyncIndicator({ enabled: true, pending_ops: 0 }).tone,
    "synced",
  );
  assert.equal(
    summarizeSyncIndicator({ enabled: true, pending_ops: 4 }).text,
    "4 pending",
  );
  assert.equal(
    summarizeSyncIndicator({ enabled: true, encrypted: true, has_passphrase: false }).text,
    "Key missing",
  );
  assert.equal(
    summarizeSyncIndicator({ enabled: true, last_error: "offline" }).tone,
    "error",
  );
  assert.equal(
    summarizeSyncIndicator({ enabled: true, pending_ops: 0 }, { syncing: true }).text,
    "Syncing…",
  );

  const originalFetch = globalThis.fetch;
  const calls = [];
  resetSyncState();
  state.locked = false;
  state.syncEnabled = true;
  state.syncStatus = {
    enabled: true,
    device_id: "d1",
    device_name: "PC",
    epoch: 1,
    high_watermark: 10,
    pending_ops: 0,
    last_synced_at: "2026-12-25T00:00:00+00:00",
    chat_id: null,
    warn_threshold: 100,
    encrypted: false,
    has_passphrase: false,
    last_error: null,
    syncing: false,
  };
  for (const sel of ["#modal-root", "#security-modal", "#context-menu", "#context-submenu", "#viewer"]) {
    document.querySelector(sel).hidden = true;
  }
  document.querySelector("#app-shell").hidden = false;
  state.selection.clear();

  globalThis.fetch = async (url, opts) => {
    const method = opts?.method || "GET";
    calls.push(`${method} ${url}`);
    if (url === "/api/v1/sync/pull") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ok: true, applied: 0, segments: 0, epoch: 1, changed: false }),
      };
    }
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify(state.syncStatus),
    };
  };

  try {
    renderSyncIndicator();
    assert.equal(document.querySelector("#sync-btn").hidden, false);
    assert.equal(document.querySelector("#sync-label").textContent, "Synced");

    // First focus pull executes and updates cooldown timestamp.
    const t0 = Date.now() + FOCUS_PULL_COOLDOWN_MS + 1000;
    await triggerFocusPull({ now: t0 });
    assert.ok(calls.includes("POST /api/v1/sync/pull"));

    // Immediate second focus pull within cooldown skips Telegram pull.
    calls.length = 0;
    await triggerFocusPull({ now: Date.now() + 5000 });
    assert.ok(!calls.includes("POST /api/v1/sync/pull"));

    // Locked or busy UI skips focus pull completely.
    state.locked = true;
    await triggerFocusPull({ now: Date.now() + FOCUS_PULL_COOLDOWN_MS * 2, force: true });
    assert.ok(!calls.includes("POST /api/v1/sync/pull"));
    state.locked = false;

    // Concurrent focus + visibilitychange events coalesce to a single Telegram pull.
    calls.length = 0;
    const tConcurrent = Date.now() + FOCUS_PULL_COOLDOWN_MS * 3;
    await Promise.all([
      triggerFocusPull({ now: tConcurrent }),
      triggerFocusPull({ now: tConcurrent }),
    ]);
    assert.equal(calls.filter((c) => c === "POST /api/v1/sync/pull").length, 1);

    // A failed focus pull still honors the 90s cooldown so offline alt-tabs never spam Telegram.
    calls.length = 0;
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url === "/api/v1/sync/pull") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ok: false, detail: "offline" }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ...state.syncStatus, last_error: "offline" }),
      };
    };
    const tFail = tConcurrent + FOCUS_PULL_COOLDOWN_MS + 5000;
    await triggerFocusPull({ now: tFail });
    await triggerFocusPull({ now: tFail + 2000 });
    assert.equal(calls.filter((c) => c === "POST /api/v1/sync/pull").length, 1);

    // Stale loadSyncStatus resolving after resetSyncState must not re-enable sync state.
    let releaseStatus;
    const statusGate = new Promise((r) => { releaseStatus = r; });
    globalThis.fetch = async () => {
      await statusGate;
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ...state.syncStatus, enabled: true }),
      };
    };
    const pendingStatus = loadSyncStatus();
    resetSyncState();
    state.syncEnabled = false;
    state.syncStatus = null;
    releaseStatus();
    await pendingStatus;
    assert.equal(state.syncEnabled, false);
    assert.equal(state.syncStatus, null);
  } finally {
    resetSyncState();
    globalThis.fetch = originalFetch;
    state.locked = false;
    state.syncEnabled = false;
    state.syncStatus = null;
  }
});

test("F-06 hierarchical breadcrumbs, smart views, and local tag views", async () => {
  const folders = [
    { id: 1, parent_id: null, name: "Media" },
    { id: 2, parent_id: 1, name: "Cinema" },
    { id: 3, parent_id: 2, name: "Sci-Fi" },
  ];
  const trail = buildBreadcrumbTrail({ kind: "folder", id: 3, title: "Sci-Fi" }, folders);
  assert.deepEqual(
    trail.map((c) => [c.label, c.current]),
    [
      ["Telegram", false],
      ["Media", false],
      ["Cinema", false],
      ["Sci-Fi", true],
    ],
  );
  assert.deepEqual(trail[2].view, { kind: "folder", id: 2, title: "Cinema" });

  // Cycle guard prevents infinite loops on corrupted parent_id chains.
  const cyclic = [
    { id: 1, parent_id: 2, name: "A" },
    { id: 2, parent_id: 1, name: "B" },
  ];
  assert.equal(buildBreadcrumbTrail({ kind: "folder", id: 1, title: "A" }, cyclic).length, 3);

  assert.deepEqual(
    buildBreadcrumbTrail({ kind: "smart", id: 7, title: "4K Movies" }, []).map((c) => c.label),
    ["Telegram", "Smart Views", "4K Movies"],
  );
  assert.deepEqual(
    buildBreadcrumbTrail({ kind: "tag", id: "4k", title: "#4k" }, []).map((c) => c.label),
    ["Telegram", "Tags", "#4k"],
  );

  // Load tags & smart views and evaluate runSmartView + runTagView.
  const originalFetch = globalThis.fetch;
  const urls = [];
  const sampleHit = {
    message: {
      chat_id: -1001,
      message_id: 55,
      file_name: "dune_4k.mkv",
      mime_type: "video/x-matroska",
      size: 2048,
      date_iso: "2026-02-01",
      has_thumb: false,
    },
    folder_ids: [3],
    tags: ["4k"],
  };
  globalThis.fetch = async (url) => {
    urls.push(url);
    if (url === "/api/v1/tags") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ tags: [{ tag: "4k", count: 1 }], by_item: { "-1001:55": ["4k"] } }),
      };
    }
    if (url === "/api/v1/tags/smart-views") {
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify([
            {
              id: 7,
              name: "4K Movies",
              query: "dune",
              kind: "video",
              min_size: 1024,
              max_size: null,
              tags: ["4k"],
              sort_order: 0,
              color: "#41d3da",
            },
          ]),
      };
    }
    return {
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify({ items: [sampleHit] }),
    };
  };

  try {
    state.folders = folders;
    await loadTagsAndSmartViews();
    assert.equal(state.smartViews.length, 1);
    assert.deepEqual(state.tagsByItem.get("-1001:55"), ["4k"]);

    state.view = { kind: "smart", id: 7, title: "4K Movies" };
    await runSmartView(7);
    assert.ok(
      urls.includes("/api/v1/folders/search?q=dune&kind=video&min_size=1024&tag=4k&limit=200"),
    );
    assert.equal(state.items.length, 1);

    urls.length = 0;
    state.view = { kind: "tag", id: "4k", title: "#4k" };
    updateSaveSmartButton();
    assert.equal(document.querySelector("#save-smart-view").hidden, false);
    assert.equal(document.querySelector("#filter-save-smart").hidden, false);
    await runTagView("4k");
    assert.deepEqual(urls, ["/api/v1/folders/search?tag=4k&limit=200"]);
    assert.equal(state.items.length, 1);

    // Pruning stale active filter tags when tags disappear avoids stuck invisible filters.
    state.tags = [{ tag: "4k", count: 1 }];
    state.filters = { kind: "", minMB: null, maxMB: null, tags: ["4k", "deleted-tag"] };
    renderFilterTagChips();
    assert.deepEqual(state.filters.tags, ["4k"]);
    state.tags = [];
    renderFilterTagChips();
    assert.deepEqual(state.filters.tags, []);
    assert.equal(document.querySelector("#filter-chip").classList.contains("active"), false);

    // loadFolders and loadTagsAndSmartViews sync #view-title on rename.
    state.view = { kind: "folder", id: 3, title: "Sci-Fi" };
    await loadFolders([
      { id: 1, parent_id: null, name: "Media", sort_order: 0 },
      { id: 2, parent_id: 1, name: "Cinema", sort_order: 0 },
      { id: 3, parent_id: 2, name: "Science Fiction", sort_order: 0 },
    ]);
    assert.equal(document.querySelector("#view-title").textContent, "Science Fiction");

    state.view = { kind: "smart", id: 7, title: "Old Title" };
    await loadTagsAndSmartViews();
    assert.equal(document.querySelector("#view-title").textContent, "4K Movies");

    // History undo chunks >2000-item bulk operations to stay within the 2000-item API cap.
    clearHistory();
    const bulkSizes = [];
    globalThis.fetch = async (url, opts) => {
      if (url === "/api/v1/folders/items/bulk-link") {
        bulkSizes.push(JSON.parse(opts.body).items.length);
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ folder_id: 3, affected: [], count: 0 }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
    };
    const bigChanges = Array.from({ length: 2500 }, (_, i) => ({
      op: "unlink",
      folderId: 3,
      chatId: 10,
      messageId: i + 1,
    }));
    recordLinkHistory("Empty big", bigChanges);
    await undoLast();
    assert.deepEqual(bulkSizes, [2000, 500]);

    // onLogout clears state.tags before resetSearchAndFilters so #filter-tags stays empty/hidden.
    state.tags = [{ tag: "secret-tag", count: 1 }];
    state.smartViews = [{ id: 7, name: "Secret View" }];
    const origQuerySelector = document.querySelector;
    document.querySelector = (sel) => (sel === "#auth-bg" ? null : origQuerySelector(sel));
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/auth/status") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ state: "logged_out" }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => '{"state":"logged_out"}' };
    };
    try {
      await onLogout();
    } finally {
      document.querySelector = origQuerySelector;
    }
    assert.equal(document.querySelector("#filter-tags-wrap").hidden, true);
    assert.equal(document.querySelector("#filter-tags").children.length, 0);
    assert.equal(document.querySelector("#sidebar-tags").hidden, true);
  } finally {
    clearHistory();
    globalThis.fetch = originalFetch;
    state.folders = [];
    state.items = [];
    state.smartViews = [];
    state.tags = [];
    state.tagsByItem = new Map();
    state.filters = { kind: "", minMB: null, maxMB: null, tags: [] };
    state.searchFolders.clear();
  }
});

test("auto-mount lifecycle handles opt-in toggle, once-per-session guard, failure fallback, and lock abort", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  try {
    state.locked = false;
    state.autoMount = false;
    state.mount = { available: true, mounted: false, mountpoint: null };
    resetAutoMountSession();

    // Off by default: no mount call.
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ enabled: true }),
      };
    };
    assert.equal(await maybeAutoMount(), false);
    assert.deepEqual(calls, []);

    assert.equal(await loadAutoMount(), true);
    assert.equal(state.autoMount, true);

    // Enabled: mounts once on startup and skips duplicate call in the same unlocked session.
    calls.length = 0;
    let mountedNow = false;
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST" && url === "/api/v1/mount") {
        mountedNow = true;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ available: true, mounted: true, mountpoint: "T:" }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ available: true, mounted: mountedNow, mountpoint: mountedNow ? "T:" : null }),
      };
    };
    assert.equal(await maybeAutoMount({ reason: "startup" }), true);
    assert.equal(calls.filter((c) => c === "POST /api/v1/mount").length, 1);
    assert.equal(await maybeAutoMount({ reason: "startup" }), false);
    assert.equal(calls.filter((c) => c === "POST /api/v1/mount").length, 1);

    // Driver unavailable or busy target fails gracefully without throwing.
    resetAutoMountSession();
    calls.length = 0;
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ available: false, mounted: false, mountpoint: null }),
      };
    };
    assert.equal(await maybeAutoMount({ reason: "startup" }), false);
    assert.equal(calls.filter((c) => c === "POST /api/v1/mount").length, 0);

    resetAutoMountSession();
    globalThis.fetch = async (url, opts) => {
      if ((opts?.method || "GET") === "POST" && url === "/api/v1/mount") {
        return {
          ok: false,
          status: 400,
          statusText: "Bad Request",
          text: async () => JSON.stringify({ detail: "Drive T: is already in use" }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ available: true, mounted: false, mountpoint: null }),
      };
    };
    assert.equal(await maybeAutoMount({ reason: "startup" }), false);

    // Locking mid-mount aborts and immediately unmounts the late result.
    resetAutoMountSession();
    calls.length = 0;
    let releaseMount;
    const mountGate = new Promise((r) => {
      releaseMount = r;
    });
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST" && url === "/api/v1/mount") {
        await mountGate;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ available: true, mounted: true, mountpoint: "T:" }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ available: true, mounted: false, mountpoint: null }),
      };
    };
    const inflight = maybeAutoMount({ reason: "startup" });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(isAutoMountInFlight(), true);
    state.locked = true;
    releaseMount();
    assert.equal(await inflight, false);
    assert.ok(calls.includes("DELETE /api/v1/mount"), "late mount while locked must unmount");

    // Sign-out mid-initMount aborts without calling POST /api/v1/mount even when unlocked.
    state.locked = false;
    resetAutoMountSession();
    calls.length = 0;
    let releaseInit;
    const initGate = new Promise((r) => {
      releaseInit = r;
    });
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "GET" && url === "/api/v1/mount") {
        await initGate;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ available: true, mounted: false, mountpoint: null }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ available: true, mounted: true, mountpoint: "T:" }),
      };
    };
    const logoutInflight = maybeAutoMount({ reason: "startup" });
    await new Promise((r) => setTimeout(r, 0));
    resetAutoMountSession(); // simulates onLogout() bumping session while state.locked stays false
    releaseInit();
    assert.equal(await logoutInflight, false);
    assert.equal(calls.filter((c) => c === "POST /api/v1/mount").length, 0);

    // Rapid lock -> unlock mid-mount chains cleanly: stale mount unmounts, new unlock remounts.
    state.locked = false;
    resetAutoMountSession();
    calls.length = 0;
    let releaseFirstMount;
    const firstMountGate = new Promise((r) => {
      releaseFirstMount = r;
    });
    let postCount = 0;
    let liveMounted = false;
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "POST" && url === "/api/v1/mount") {
        postCount++;
        if (postCount === 1) await firstMountGate;
        liveMounted = true;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ available: true, mounted: true, mountpoint: "T:" }),
        };
      }
      if (method === "DELETE" && url === "/api/v1/mount") {
        liveMounted = false;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ available: true, mounted: false, mountpoint: null }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ available: true, mounted: liveMounted, mountpoint: liveMounted ? "T:" : null }),
      };
    };
    const staleMount = maybeAutoMount({ reason: "startup" });
    await new Promise((r) => setTimeout(r, 0));
    assert.equal(isAutoMountInFlight(), true);
    // Simulate lock + immediate unlock before the first POST finishes.
    resetAutoMountSession();
    const unlockRemount = maybeAutoMount({ force: true, reason: "remount" });
    releaseFirstMount();
    assert.equal(await staleMount, false);
    assert.equal(await unlockRemount, true);
    assert.equal(liveMounted, true);
    assert.deepEqual(
      calls.filter((c) => c !== "GET /api/v1/mount"),
      ["POST /api/v1/mount", "DELETE /api/v1/mount", "POST /api/v1/mount"],
    );
  } finally {
    globalThis.fetch = originalFetch;
    state.locked = false;
    state.autoMount = false;
    state.mount = { available: false, mounted: false, mountpoint: null };
    resetAutoMountSession();
  }
});

test("system health formatting redacts local log path and modal ignores stale or locked loads", async () => {
  const sample = {
    version: "1.0.0",
    python_version: "3.11.9",
    platform: "win32",
    cryptg_available: true,
    ffmpeg: { available: true, ffmpeg_available: true, ffprobe_available: true, version: "7.1" },
    players: {
      preferred: "mpv",
      available: { vlc: true, frame: false, mpv: true, iina: false },
      detected: ["VLC", "mpv"],
    },
    mount: {
      available: true,
      backend: "WinFsp",
      mounted: false,
      mountpoint: null,
      default_mountpoint: "T:",
      auto_mount: true,
      hint: null,
    },
    flood_gate: { active: true, wait_seconds: 8.5 },
    thumbnail_cache: { files: 12, bytes: 2048, max_bytes: 1048576 },
    logs: {
      path: "C:\\Users\\secretuser\\.corbula\\app.log",
      exists: true,
      bytes: 512,
      total_bytes: 1024,
      files: 2,
      level: "INFO",
    },
    database: { bytes: 8192 },
  };

  const rows = summarizeHealthRows(sample);
  assert.equal(rows.length, 8);
  assert.equal(rows.find((r) => r.key === "cryptg").tone, "ok");
  assert.equal(rows.find((r) => r.key === "ffmpeg").badge, "v7.1");
  assert.equal(rows.find((r) => r.key === "players").badge, "VLC · mpv");
  assert.equal(rows.find((r) => r.key === "flood_gate").tone, "warn");

  const copied = formatHealthCopyText(sample);
  assert.match(copied, /Corbula 1\.0\.0/);
  assert.match(copied, /VLC · mpv/);
  assert.match(copied, /\(T:\)/);
  assert.ok(!copied.includes("secretuser"), "copied diagnostics must not leak local username path");

  // POSIX home mount paths are redacted on copy, non-numeric ffmpeg versions avoid "vn...",
  // uninstalled preferred players warn, and rotated logs report bytes even if app.log is absent.
  const posixSample = {
    ...sample,
    platform: "darwin",
    ffmpeg: { available: true, ffmpeg_available: true, ffprobe_available: true, version: "n7.1" },
    players: {
      preferred: "iina",
      available: { vlc: true, frame: false, mpv: false, iina: false },
      detected: ["VLC"],
    },
    mount: {
      available: true,
      backend: "FUSE (macFUSE / FUSE-T)",
      mounted: true,
      mountpoint: "/Users/secretuser/CorbulaDrive",
      default_mountpoint: "/Users/secretuser/CorbulaDrive",
      auto_mount: false,
      hint: null,
    },
    logs: {
      path: "/Users/secretuser/.corbula/app.log",
      exists: false,
      bytes: 0,
      total_bytes: 2048,
      files: 1,
      level: "INFO",
    },
  };
  const posixRows = summarizeHealthRows(posixSample);
  assert.equal(posixRows.find((r) => r.key === "ffmpeg").badge, "n7.1");
  assert.equal(posixRows.find((r) => r.key === "players").tone, "warn");
  assert.match(posixRows.find((r) => r.key === "players").detail, /IINA.*not installed/);
  assert.equal(posixRows.find((r) => r.key === "logs").badge, "2.0 KB");
  const posixCopied = formatHealthCopyText(posixSample);
  assert.ok(!posixCopied.includes("secretuser"), "POSIX mount path must be redacted on copy");
  assert.match(posixCopied, /at <local path>/);

  const originalFetch = globalThis.fetch;
  try {
    state.locked = false;
    state.passcodeSet = true;
    globalThis.fetch = async () => ({
      ok: true,
      status: 200,
      statusText: "OK",
      text: async () => JSON.stringify(sample),
    });
    await openHealthModal();
    assert.equal(document.querySelector("#health-modal").hidden, false);
    assert.equal(document.querySelector("#health-rows").children.length, 8);
    assert.equal(document.querySelector("#health-copy").disabled, false);

    // lockApp closes the System Health modal and wipes rendered rows, meta, and errors.
    document.querySelector("#health-error").hidden = false;
    document.querySelector("#health-error").textContent = "stale error";
    lockApp();
    assert.equal(document.querySelector("#health-modal").hidden, true);
    assert.equal(document.querySelector("#health-rows").children.length, 0);
    assert.equal(document.querySelector("#health-meta").textContent, "");
    assert.equal(document.querySelector("#health-error").hidden, true);
    assert.equal(document.querySelector("#health-copy").disabled, true);
  } finally {
    globalThis.fetch = originalFetch;
    state.locked = false;
    state.passcodeSet = false;
    closeHealthModal();
  }
});

test("F-08 Phase 5 Auto-GC modal controls, auto-create flow, saveSyncSettings, and warning suppression", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  resetSyncState();
  state.locked = false;
  state.view = { kind: "place", id: "downloads", title: "Downloads" };
  state.savedMessages = { chat_id: 777, title: "Saved Messages" };
  state.dialogs = [
    { chat_id: -1001, title: "Archive" },
    { chat_id: -100555, title: "Corbula Sync" },
  ];
  state.hiddenChannels = new Set([-100555]);

  try {
    // 1. Saved Messages: Auto-GC disabled, Auto-create button + Warn + Safe Prune visible.
    state.syncEnabled = true;
    state.syncStatus = {
      enabled: true,
      device_id: "d1",
      device_name: "PC",
      epoch: 1,
      high_watermark: 10,
      pending_ops: 0,
      last_synced_at: null,
      chat_id: null,
      warn_threshold: 100,
      encrypted: false,
      has_passphrase: false,
      auto_gc_supported: false,
      auto_gc_enabled: true,
      managed_chat_id: null,
    };
    renderSyncModal();
    assert.equal(document.querySelector("#sec-sync-auto-gc").disabled, true);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, false);
    assert.equal(document.querySelector("#sec-sync-auto-gc-status").textContent, "Unavailable");
    assert.match(document.querySelector("#sec-sync-auto-gc-note").textContent, /private sync channel/);
    assert.equal(document.querySelector("#sec-sync-auto-create-wrap").hidden, false);
    assert.equal(document.querySelector("#sec-sync-warn-wrap").hidden, false);
    assert.equal(document.querySelector("#sec-sync-prune").hidden, false);

    // 2. Auto-GC active on managed private channel: toggle checked, Warn + Prune + Auto-create hidden.
    state.syncStatus = {
      ...state.syncStatus,
      chat_id: -100555,
      auto_gc_supported: true,
      auto_gc_enabled: true,
      managed_chat_id: -100555,
    };
    renderSyncModal();
    assert.equal(document.querySelector("#sec-sync-channel").value, "-100555");
    assert.equal(document.querySelector("#sec-sync-auto-gc").disabled, false);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, true);
    assert.equal(document.querySelector("#sec-sync-auto-gc-status").textContent, "On");
    assert.equal(document.querySelector("#sec-sync-auto-create-wrap").hidden, true);
    assert.equal(document.querySelector("#sec-sync-warn-wrap").hidden, true);
    assert.equal(document.querySelector("#sec-sync-prune").hidden, true);
    assert.equal(document.querySelector("#sec-sync-prune-panel").hidden, true);

    // Switching dropdown to Saved Messages and back preserves the Auto-GC preference.
    document.querySelector("#sec-sync-channel").value = "";
    updateSyncAutoGcControls();
    assert.equal(document.querySelector("#sec-sync-auto-gc").disabled, true);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, false);
    assert.equal(document.querySelector("#sec-sync-auto-create-wrap").hidden, false);
    document.querySelector("#sec-sync-channel").value = "-100555";
    updateSyncAutoGcControls();
    assert.equal(document.querySelector("#sec-sync-auto-gc").disabled, false);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, true);
    assert.equal(document.querySelector("#sec-sync-warn-wrap").hidden, true);

    // 3. Auto-GC manually disabled on private channel: manual Warn + Safe Prune accessible again.
    state.syncStatus = { ...state.syncStatus, auto_gc_enabled: false };
    renderSyncModal();
    assert.equal(document.querySelector("#sec-sync-auto-gc").disabled, false);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, false);
    assert.equal(document.querySelector("#sec-sync-auto-gc-status").textContent, "Off");
    assert.equal(document.querySelector("#sec-sync-warn-wrap").hidden, false);
    assert.equal(document.querySelector("#sec-sync-prune").hidden, false);

    // 4. maybeWarnSyncSegments makes 0 HTTP requests when Auto-GC is active, and warns on Saved Messages.
    const toastsEl = document.querySelector("#toasts");
    toastsEl.replaceChildren();
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url === "/api/v1/sync/segment-count") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ count: 150, threshold: 100, over: true, chat_id: null }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    state.syncStatus = { ...state.syncStatus, auto_gc_supported: true, auto_gc_enabled: true };
    await maybeWarnSyncSegments();
    assert.deepEqual(calls, []);
    assert.equal(toastsEl.children.length, 0);

    state.syncStatus = { ...state.syncStatus, chat_id: null, auto_gc_supported: false, auto_gc_enabled: true };
    await maybeWarnSyncSegments();
    assert.deepEqual(calls, ["GET /api/v1/sync/segment-count"]);
    assert.equal(toastsEl.children.length, 1);

    // 5. initSync loads sync status first and skips segment-count on Auto-GC channels.
    calls.length = 0;
    const autoGcStatus = {
      enabled: true,
      device_id: "d1",
      device_name: "PC",
      epoch: 1,
      high_watermark: 12,
      pending_ops: 0,
      last_synced_at: null,
      chat_id: -100555,
      warn_threshold: 100,
      encrypted: false,
      has_passphrase: false,
      auto_gc_supported: true,
      auto_gc_enabled: true,
      managed_chat_id: -100555,
    };
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url === "/api/v1/sync/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(autoGcStatus) };
      }
      if (url === "/api/v1/sync/pull") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ok: true, applied: 0, segments: 0, epoch: 1, changed: false }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    state.syncStatus = null;
    await initSync();
    assert.equal(calls.includes("GET /api/v1/sync/segment-count"), false);

    // 6. onAutoCreateSyncChannel calls /channel/auto-create, reloads dialogs once, and selects the channel.
    calls.length = 0;
    state.dialogs = [{ chat_id: -1001, title: "Archive" }];
    state.hiddenChannels = new Set();
    state.syncEnabled = false;
    state.syncStatus = { ...autoGcStatus, enabled: false, chat_id: null, managed_chat_id: null, auto_gc_supported: false };
    renderSyncModal();
    assert.equal(document.querySelector("#sec-sync-channel").value, AUTO_SYNC_CHANNEL_VALUE);
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url === "/api/v1/sync/channel/auto-create") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify({ chat_id: -100888, title: "Corbula Sync", created: true, hidden: true }),
        };
      }
      if (url === "/api/v1/chats?refresh=true") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify([
              { chat_id: -1001, title: "Archive" },
              { chat_id: -100888, title: "Corbula Sync" },
            ]),
        };
      }
      if (url === "/api/v1/settings/hidden-channels") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [-100888] }) };
      }
      if (url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [] }) };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ colors: {} }) };
      }
      if (url === "/api/v1/chats/saved-messages") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(state.savedMessages) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    const created = await onAutoCreateSyncChannel();
    assert.equal(created.chat_id, -100888);
    assert.equal(document.querySelector("#sec-sync-channel").value, "-100888");
    assert.equal(state.hiddenChannels.has(-100888), true);
    assert.equal(document.querySelector("#sec-sync-auto-create-wrap").hidden, true);
    assert.equal(document.querySelector("#sec-sync-auto-gc").checked, true);
    assert.equal(calls.filter((c) => c === "GET /api/v1/chats?refresh=true").length, 1);

    // 409 conflict on auto-create surfaces error in modal and re-enables button.
    globalThis.fetch = async () => ({
      ok: false,
      status: 409,
      statusText: "Conflict",
      text: async () => JSON.stringify({ detail: "Channel limit reached" }),
    });
    assert.equal(await onAutoCreateSyncChannel(), null);
    assert.equal(document.querySelector("#sec-error").hidden, false);
    assert.equal(document.querySelector("#sec-error").textContent, "Channel limit reached");
    assert.equal(document.querySelector("#sec-sync-auto-create").disabled, false);

    // 7. saveSyncSettings with "__auto__" sends auto_create_channel: true (no chat_id) and reloads dialogs once;
    //    disabled sync with "__auto__" never asks backend to auto-create; explicit Saved Messages sends chat_id: 0.
    const bodies = [];
    calls.length = 0;
    state.dialogs = [{ chat_id: -1001, title: "Archive" }];
    state.hiddenChannels = new Set();
    state.syncEnabled = false;
    state.syncStatus = { ...autoGcStatus, enabled: false, chat_id: null, managed_chat_id: null, auto_gc_supported: false };
    renderSyncModal();
    document.querySelector("#sec-sync-enabled").checked = false;
    document.querySelector("#sec-sync-channel").value = AUTO_SYNC_CHANNEL_VALUE;
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "PUT" && url === "/api/v1/sync/settings") {
        const body = JSON.parse(opts.body);
        bodies.push(body);
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify(
              body.enabled
                ? { ...autoGcStatus, chat_id: body.chat_id === 0 ? null : -100999, managed_chat_id: body.auto_create_channel ? -100999 : null, auto_gc_supported: body.chat_id !== 0 }
                : { ...autoGcStatus, enabled: false, chat_id: null, managed_chat_id: null, auto_gc_supported: false },
            ),
        };
      }
      if (url === "/api/v1/sync/status") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify(state.syncStatus),
        };
      }
      if (url === "/api/v1/sync/pull") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ok: true, applied: 0, segments: 0, epoch: 1, changed: false }),
        };
      }
      if (url === "/api/v1/folders") {
        return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
      }
      if (url === "/api/v1/tags") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"tags":[],"by_item":{}}' };
      }
      if (url === "/api/v1/tags/smart-views") {
        return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
      }
      if (url === "/api/v1/chats?refresh=true") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify([{ chat_id: -100999, title: "Corbula Sync" }]),
        };
      }
      if (url === "/api/v1/settings/hidden-channels") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [-100999] }) };
      }
      if (url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [] }) };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ colors: {} }) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(state.savedMessages) };
    };
    await saveSyncSettings();
    assert.equal(bodies[0].enabled, false);
    assert.equal(bodies[0].auto_create_channel, false);
    assert.equal("chat_id" in bodies[0], false);

    bodies.length = 0;
    calls.length = 0;
    document.querySelector("#sec-sync-enabled").checked = true;
    document.querySelector("#sec-sync-device").value = "Desk";
    document.querySelector("#sec-sync-channel").value = AUTO_SYNC_CHANNEL_VALUE;
    await saveSyncSettings();
    assert.equal(bodies[0].auto_create_channel, true);
    assert.equal(bodies[0].auto_gc, true);
    assert.equal("chat_id" in bodies[0], false);
    assert.equal(calls.filter((c) => c === "GET /api/v1/chats?refresh=true").length, 1);
    // loadDialogs(true) already refreshed hidden_channels — no redundant reloadChannelPrefs call.
    assert.equal(calls.filter((c) => c === "GET /api/v1/settings/hidden-channels").length, 1);

    // Explicit Saved Messages selection sends chat_id: 0 and auto_create_channel: false.
    bodies.length = 0;
    document.querySelector("#sec-sync-channel").value = "";
    updateSyncAutoGcControls();
    await saveSyncSettings();
    assert.equal(bodies[0].chat_id, 0);
    assert.equal(bodies[0].auto_create_channel, false);

    // 8. Locking/resetting mid-saveSyncSettings aborts cleanly without mutating cleared state.
    let releaseSave;
    const saveGate = new Promise((r) => { releaseSave = r; });
    globalThis.fetch = async () => {
      await saveGate;
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(autoGcStatus) };
    };
    const pendingSave = saveSyncSettings();
    resetSyncState();
    assert.equal(document.querySelector("#sync-btn").hidden, true);
    releaseSave();
    assert.equal(await pendingSave, false);
    assert.equal(state.syncEnabled, false);
    assert.equal(state.syncStatus, null);

    // 9. Phase 5 regression checks: legacy channel Auto-GC support, warn_threshold=0 skip,
    //    auto-create/save mutual exclusion + prefs fallback, epoch history clear, encrypted join.
    assert.equal(
      isChannelAutoGcSupported(
        "-1001",
        { chat_id: -1001, auto_gc_supported: false, managed_chat_id: null },
        [{ chat_id: -1001, title: "Archive" }],
        state.savedMessages,
      ),
      true,
    );
    assert.equal(
      isChannelAutoGcSupported(
        "777",
        { chat_id: null, auto_gc_supported: false, managed_chat_id: null },
        [{ chat_id: 777, title: "Saved Messages" }],
        state.savedMessages,
      ),
      false,
    );
    assert.equal(
      isChannelAutoGcSupported(
        "-100404",
        { chat_id: -100404, auto_gc_supported: false, managed_chat_id: null },
        [{ chat_id: -1001, title: "Archive" }],
        state.savedMessages,
      ),
      false,
    );

    calls.length = 0;
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    state.syncStatus = {
      ...autoGcStatus,
      chat_id: null,
      auto_gc_supported: false,
      warn_threshold: 0,
    };
    await maybeWarnSyncSegments();
    assert.deepEqual(calls, []);

    // Auto-create refuses concurrent execution while #sec-save is disabled, and falls back
    // to reloadChannelPrefs when GET /chats?refresh=true fails transiently.
    document.querySelector("#sec-save").disabled = true;
    assert.equal(await onAutoCreateSyncChannel(), null);
    document.querySelector("#sec-save").disabled = false;

    calls.length = 0;
    state.dialogs = [{ chat_id: -100888, title: "Corbula Sync" }];
    state.hiddenChannels = new Set();
    let saveDisabledDuringCreate = false;
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      if (url === "/api/v1/sync/channel/auto-create") {
        saveDisabledDuringCreate = document.querySelector("#sec-save").disabled;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify({ chat_id: -100888, title: "Corbula Sync", created: false, hidden: true }),
        };
      }
      if (url === "/api/v1/chats?refresh=true") {
        throw new Error("Transient Telegram error");
      }
      if (url === "/api/v1/settings/hidden-channels") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [-100888] }) };
      }
      if (url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [] }) };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ colors: {} }) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    const fallbackCreated = await onAutoCreateSyncChannel();
    assert.equal(fallbackCreated.chat_id, -100888);
    assert.equal(saveDisabledDuringCreate, true);
    assert.equal(document.querySelector("#sec-save").disabled, false);
    assert.equal(state.hiddenChannels.has(-100888), true);

    // saveSyncSettings truncates fractional warn_threshold, clears undo history on backend
    // epoch replacement, and skips duplicate pull + keeps modal open on encrypted Key missing.
    clearHistory();
    pushHistory("Pre-sync edit", async () => {}, async () => {});
    assert.equal(historySizes().undo, 1);
    calls.length = 0;
    bodies.length = 0;
    state.dialogs = [{ chat_id: -1001, title: "Archive" }];
    state.hiddenChannels = new Set();
    state.syncEnabled = false;
    state.syncStatus = {
      ...autoGcStatus,
      enabled: false,
      epoch: 1,
      chat_id: null,
      managed_chat_id: null,
      auto_gc_supported: false,
    };
    renderSyncModal();
    // Seed lastKnownEpoch = 1 via loadSyncStatus.
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (url === "/api/v1/sync/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(state.syncStatus) };
      }
      if (method === "PUT" && url === "/api/v1/sync/settings") {
        bodies.push(JSON.parse(opts.body));
        const nextStatus = {
          ...autoGcStatus,
          enabled: true,
          epoch: 4,
          chat_id: -100999,
          managed_chat_id: -100999,
        };
        state.syncStatus = nextStatus;
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(nextStatus) };
      }
      if (url === "/api/v1/sync/pull") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ok: true, applied: 0, segments: 0, epoch: 4, changed: false }),
        };
      }
      if (url === "/api/v1/folders" || url === "/api/v1/tags/smart-views") {
        return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
      }
      if (url === "/api/v1/tags") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"tags":[],"by_item":{}}' };
      }
      if (url === "/api/v1/chats?refresh=true") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify([{ chat_id: -100999, title: "Corbula Sync" }]),
        };
      }
      if (url === "/api/v1/settings/hidden-channels") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [-100999] }) };
      }
      if (url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [] }) };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ colors: {} }) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(state.savedMessages) };
    };
    await loadSyncStatus();
    document.querySelector("#sec-sync-enabled").checked = true;
    document.querySelector("#sec-sync-warn").value = "42.9";
    document.querySelector("#sec-sync-channel").value = AUTO_SYNC_CHANNEL_VALUE;
    assert.equal(await saveSyncSettings(), true);
    assert.equal(bodies[0].warn_threshold, 42);
    assert.equal(historySizes().undo, 0);

    // Joining an encrypted channel returns false (keeps Security modal open) with 0 extra /sync/pull.
    calls.length = 0;
    state.dialogs = [{ chat_id: -1001, title: "Archive" }];
    state.hiddenChannels = new Set();
    state.syncEnabled = false;
    state.syncStatus = {
      ...autoGcStatus,
      enabled: false,
      chat_id: null,
      managed_chat_id: null,
      auto_gc_supported: false,
    };
    renderSyncModal();
    document.querySelector("#sec-sync-enabled").checked = true;
    document.querySelector("#sec-sync-channel").value = AUTO_SYNC_CHANNEL_VALUE;
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (method === "PUT" && url === "/api/v1/sync/settings") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify({
              ...autoGcStatus,
              enabled: true,
              chat_id: -100777,
              managed_chat_id: -100777,
              encrypted: true,
              has_passphrase: false,
              last_error: "Sync passphrase required",
            }),
        };
      }
      if (url === "/api/v1/folders" || url === "/api/v1/tags/smart-views") {
        return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
      }
      if (url === "/api/v1/tags") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"tags":[],"by_item":{}}' };
      }
      if (url === "/api/v1/chats?refresh=true") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify([{ chat_id: -100777, title: "Corbula Sync" }]),
        };
      }
      if (url === "/api/v1/settings/hidden-channels") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [-100777] }) };
      }
      if (url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ chat_ids: [] }) };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ colors: {} }) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(state.savedMessages) };
    };
    assert.equal(await saveSyncSettings(), false);
    assert.equal(calls.includes("POST /api/v1/sync/pull"), false);
    assert.equal(calls.filter((c) => c === "GET /api/v1/chats?refresh=true").length, 1);
    assert.equal(document.querySelector("#sec-sync-enc-status").textContent, "Key missing");
    assert.equal(document.querySelector("#sec-error").hidden, false);
    assert.match(document.querySelector("#sec-error").textContent, /passphrase/i);

    // 10. Phase 7 audit: logout/reset mid-encryption save must not repopulate cleared sync state.
    let releaseEnc;
    const encGate = new Promise((r) => { releaseEnc = r; });
    state.syncEnabled = true;
    state.syncStatus = { ...autoGcStatus };
    document.querySelector("#sec-sync-passphrase").value = "passphrase-secret-123";
    document.querySelector("#sec-sync-passphrase-confirm").value = "passphrase-secret-123";
    globalThis.fetch = async () => {
      await encGate;
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ...autoGcStatus, encrypted: true, has_passphrase: true }),
      };
    };
    const encPromise = onSaveSyncEncryption();
    resetSyncState();
    releaseEnc();
    await encPromise;
    assert.equal(state.syncEnabled, false);
    assert.equal(state.syncStatus, null);
    assert.equal(document.querySelector("#sync-btn").hidden, true);

    let releaseDisable;
    const disableGate = new Promise((r) => { releaseDisable = r; });
    state.syncEnabled = true;
    state.syncStatus = { ...autoGcStatus, encrypted: true, has_passphrase: true };
    globalThis.fetch = async () => {
      await disableGate;
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({ ...autoGcStatus, encrypted: false, has_passphrase: false }),
      };
    };
    const disablePromise = onDisableSyncEncryption();
    resetSyncState();
    releaseDisable();
    await disablePromise;
    assert.equal(state.syncEnabled, false);
    assert.equal(state.syncStatus, null);
    assert.equal(document.querySelector("#sync-btn").hidden, true);

    // Disabling encryption clears any prior UI sync error from the status-bar indicator.
    state.syncEnabled = true;
    state.syncStatus = { ...autoGcStatus, encrypted: true, has_passphrase: true, last_error: null };
    globalThis.fetch = async (url, opts) => {
      if ((opts?.method || "GET") === "POST" && url === "/api/v1/sync/pull") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ok: false, detail: "decrypt error" }),
        };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () =>
          JSON.stringify({ ...autoGcStatus, encrypted: false, has_passphrase: false, last_error: null }),
      };
    };
    await pullSync({ silent: true });
    assert.equal(document.querySelector("#sync-label").textContent, "Sync error");
    await onDisableSyncEncryption();
    assert.equal(document.querySelector("#sync-label").textContent, "Synced");
  } finally {
    resetSyncState();
    clearHistory();
    document.querySelector("#sec-save").disabled = false;
    globalThis.fetch = originalFetch;
    state.locked = false;
    state.syncEnabled = false;
    state.syncStatus = null;
    state.dialogs = [];
    state.savedMessages = null;
    state.hiddenChannels = new Set();
  }
});

test("Phase 0-1 mock DOM helpers, address-bar slash separators, and view-mode aria-pressed sync", () => {
  // Mock DOM extensions in _register.mjs remain backward-compatible and support Phases 2-5.
  assert.ok(document.documentElement);
  document.documentElement.style.setProperty("--sidebar-w", "240px");
  assert.equal(document.documentElement.style.getPropertyValue("--sidebar-w"), "240px");
  document.documentElement.style.removeProperty("--sidebar-w");
  assert.equal(document.documentElement.style.getPropertyValue("--sidebar-w"), "");

  const section = document.createElement("section");
  section.className = "sb-section";
  const row = document.createElement("li");
  row.setAttribute("data-folder-id", "42");
  row.setAttribute("aria-expanded", "true");
  const child = document.createElement("span");
  row.appendChild(child);
  section.appendChild(row);
  assert.equal(row.getAttribute("aria-expanded"), "true");
  assert.equal(row.dataset.folderId, "42");
  assert.equal(child.closest("li[data-folder-id]"), row);
  assert.equal(child.closest(".sb-section"), section);
  assert.equal(child.closest(".missing"), null);
  row.removeAttribute("aria-expanded");
  assert.equal(row.getAttribute("aria-expanded"), "");

  // Address bar emits accessible "/" separators.
  const prevView = state.view;
  const prevFolders = state.folders;
  const prevViewMode = state.viewMode;
  const origQueryAll = document.querySelectorAll;
  const origStorage = globalThis.localStorage;
  try {
    state.folders = [
      { id: 1, parent_id: null, name: "Media" },
      { id: 2, parent_id: 1, name: "Cinema" },
    ];
    state.view = { kind: "folder", id: 2, title: "Cinema" };
    renderPathbar();
    const pbChildren = document.querySelector("#pathbar").children;
    const seps = pbChildren.filter((c) => c.className === "path-sep");
    assert.equal(seps.length, 2);
    assert.equal(seps[0].textContent, "/");
    assert.equal(seps[0].getAttribute("aria-hidden"), "true");

    // applyViewMode toggles active class and aria-pressed on .hb-view buttons.
    const gridBtn = document.createElement("button");
    gridBtn.dataset.viewMode = "grid";
    const listBtn = document.createElement("button");
    listBtn.dataset.viewMode = "list";
    document.querySelectorAll = (sel) => (sel === ".hb-view [data-view-mode]" ? [gridBtn, listBtn] : []);
    globalThis.localStorage = { getItem: () => null, setItem: () => {} };

    applyViewMode("list");
    assert.equal(listBtn.classList.contains("active"), true);
    assert.equal(listBtn.getAttribute("aria-pressed"), "true");
    assert.equal(gridBtn.classList.contains("active"), false);
    assert.equal(gridBtn.getAttribute("aria-pressed"), "false");

    applyViewMode("grid");
    assert.equal(gridBtn.getAttribute("aria-pressed"), "true");
    assert.equal(listBtn.getAttribute("aria-pressed"), "false");
  } finally {
    document.querySelectorAll = origQueryAll;
    globalThis.localStorage = origStorage;
    state.view = prevView;
    state.folders = prevFolders;
    state.viewMode = prevViewMode;
  }
});

test("Phase 2 sidebar resize clamping, collapse persistence/ARIA, expandable tree, cycle guard, and logout cleanup", async () => {
  assert.equal(clampSidebarWidth(null), SIDEBAR_DEFAULT_WIDTH);
  assert.equal(clampSidebarWidth(""), SIDEBAR_DEFAULT_WIDTH);
  assert.equal(clampSidebarWidth("not-a-number"), SIDEBAR_DEFAULT_WIDTH);
  assert.equal(clampSidebarWidth(100), SIDEBAR_MIN_WIDTH);
  assert.equal(clampSidebarWidth(999), SIDEBAR_MAX_WIDTH);
  assert.equal(clampSidebarWidth(265.6), 266);

  const store = new Map();
  const origStorage = globalThis.localStorage;
  const origFetch = globalThis.fetch;
  const origQuerySelector = document.querySelector;
  const origQueryAll = document.querySelectorAll;
  const prevWidth = state.sidebarWidth;
  const prevCollapsed = state.sidebarCollapsed;
  const prevFolders = state.folders;
  const prevView = state.view;
  const prevCollapsedFolders = new Set(state.collapsedFolders);
  const prevCollapsedSections = new Set(state.collapsedSections);

  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    // 1. Width persistence and CSS custom property + separator ARIA.
    assert.equal(setSidebarWidth(312), 312);
    assert.equal(store.get(SIDEBAR_WIDTH_KEY), "312");
    assert.equal(document.documentElement.style.getPropertyValue("--sidebar-w"), "312px");
    assert.equal(document.querySelector("#sidebar-resizer").getAttribute("aria-valuenow"), "312");

    // 2. Collapse toggle updates hidden state, ARIA attributes, and localStorage.
    state.sidebarCollapsed = false;
    applySidebarLayout();
    assert.equal(document.querySelector("#sidebar").hidden, false);
    assert.equal(document.querySelector("#sidebar-resizer").hidden, false);
    assert.equal(document.querySelector("#toggle-sidebar").getAttribute("aria-expanded"), "true");
    assert.equal(document.querySelector("#toggle-sidebar").getAttribute("aria-pressed"), "true");

    assert.equal(toggleSidebarCollapsed(), true);
    assert.equal(store.get(SIDEBAR_COLLAPSED_KEY), "1");
    assert.equal(document.querySelector("#sidebar").hidden, true);
    assert.equal(document.querySelector("#sidebar-resizer").hidden, true);
    assert.equal(document.querySelector("#toggle-sidebar").getAttribute("aria-expanded"), "false");
    assert.equal(document.querySelector("#toggle-sidebar").getAttribute("aria-pressed"), "false");

    assert.equal(toggleSidebarCollapsed(), false);
    assert.equal(store.get(SIDEBAR_COLLAPSED_KEY), "0");
    assert.equal(document.querySelector("#sidebar").hidden, false);

    // 3. Collapsible sections persist locally and toggle .collapsed + aria-expanded.
    const sec = document.createElement("section");
    sec.dataset.section = "bookmarks";
    const secBtn = document.createElement("button");
    sec.querySelector = (s) => (s === "[data-section-toggle]" ? secBtn : null);
    document.querySelectorAll = (s) => (s === ".sb-section[data-section]" ? [sec] : []);
    state.collapsedSections.clear();
    assert.equal(toggleSectionCollapsed("bookmarks"), true);
    assert.equal(sec.classList.contains("collapsed"), true);
    assert.equal(secBtn.getAttribute("aria-expanded"), "false");
    assert.equal(toggleSectionCollapsed("bookmarks"), false);
    assert.equal(sec.classList.contains("collapsed"), false);
    assert.equal(secBtn.getAttribute("aria-expanded"), "true");
    document.querySelectorAll = origQueryAll;

    // 4. Folder tree hides descendants of collapsed folders, expands ancestors automatically,
    //    and survives corrupted parent_id cycles (CR-016).
    const tree = [
      { id: 1, parent_id: null, name: "Media", sort_order: 0 },
      { id: 2, parent_id: 1, name: "Cinema", sort_order: 0 },
      { id: 3, parent_id: 2, name: "Sci-Fi", sort_order: 0 },
      { id: 4, parent_id: null, name: "Docs", sort_order: 1 },
    ];
    state.view = { kind: "place", id: "downloads", title: "Downloads" };
    state.collapsedFolders.clear();
    await loadFolders(tree, { refreshHome: false });
    const rowsAll = document.querySelector("#folders").children;
    assert.deepEqual(
      rowsAll.map((r) => Number(r.dataset.folderId)),
      [1, 2, 3, 4],
    );
    // Parent folder has a chevron button; leaf folder has a spacer span.
    assert.equal(rowsAll[0].children[0].className, "sb-chevron");
    assert.equal(rowsAll[0].children[0].getAttribute("aria-expanded"), "true");
    assert.equal(rowsAll[3].children[0].className, "sb-chevron-spacer");

    // Collapsing folder 1 hides both child 2 and grandchild 3.
    assert.equal(toggleFolderCollapsed(1), true);
    const rowsCollapsed = document.querySelector("#folders").children;
    assert.deepEqual(
      rowsCollapsed.map((r) => Number(r.dataset.folderId)),
      [1, 4],
    );
    assert.equal(rowsCollapsed[0].children[0].getAttribute("aria-expanded"), "false");

    // Collapse folder 2 as well, then expandAncestorsOf(3) expands both 2 and 1.
    state.collapsedFolders.add(2);
    assert.equal(expandAncestorsOf(3), true);
    assert.equal(state.collapsedFolders.has(1), false);
    assert.equal(state.collapsedFolders.has(2), false);
    assert.deepEqual(
      document.querySelector("#folders").children.map((r) => Number(r.dataset.folderId)),
      [1, 2, 3, 4],
    );

    // Corrupted parent_id cycle terminates safely in both loadFolders and expandAncestorsOf.
    const cyclic = [
      { id: 10, parent_id: null, name: "Root", sort_order: 0 },
      { id: 11, parent_id: 12, name: "LoopA", sort_order: 0 },
      { id: 12, parent_id: 11, name: "LoopB", sort_order: 0 },
    ];
    state.collapsedFolders.clear();
    state.collapsedFolders.add(11);
    state.collapsedFolders.add(12);
    await loadFolders(cyclic, { refreshHome: false });
    assert.equal(expandAncestorsOf(11), true);
    assert.equal(state.collapsedFolders.has(12), false);

    // 5. onLogout clears account-specific collapsedFolders while keeping device sidebar width.
    state.collapsedFolders.add(1);
    state.sidebarWidth = 312;
    document.querySelector = (sel) => (sel === "#auth-bg" ? null : origQuerySelector(sel));
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/auth/status") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ state: "logged_out" }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => '{"state":"logged_out"}' };
    };
    await onLogout();
    assert.equal(state.collapsedFolders.size, 0);
    assert.equal(state.sidebarWidth, 312);
  } finally {
    document.querySelector = origQuerySelector;
    document.querySelectorAll = origQueryAll;
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    state.sidebarWidth = prevWidth;
    state.sidebarCollapsed = prevCollapsed;
    state.folders = prevFolders;
    state.view = prevView;
    state.collapsedFolders = prevCollapsedFolders;
    state.collapsedSections = prevCollapsedSections;
    applySidebarLayout();
  }
});

test("Phase 3 Details view, bidirectional multi-column sort, formatShortDate, Shift+Click range, Ctrl+A, and vector MIME icons", () => {
  // 1. formatShortDate handles ISO dates, datetimes, missing, invalid, and impossible calendar dates.
  assert.equal(formatShortDate("2026-02-01"), "2026-02-01");
  assert.equal(formatShortDate("2026-12-25T22:18:52+00:00"), "2026-12-25");
  assert.equal(formatShortDate(""), "—");
  assert.equal(formatShortDate(null), "—");
  assert.equal(formatShortDate("not-a-date"), "—");
  assert.equal(formatShortDate("2026-02-31"), "—");

  // 2. sortItems across Newest, Name, Size, Type in both asc and desc (including missing size/date).
  const sample = [
    { chat_id: -1, message_id: 1, file_name: "clip10.mp4", mime_type: "video/mp4", size: 500, date_iso: "2026-01-10" },
    { chat_id: -1, message_id: 2, file_name: "clip2.mkv", mime_type: "video/x-matroska", size: 1200, date_iso: "2026-03-01" },
    { chat_id: -1, message_id: 3, file_name: "alpha.pdf", mime_type: "application/pdf", size: null, date_iso: null },
    { chat_id: -1, message_id: 4, file_name: "beta.jpg", mime_type: "image/jpeg", size: 200, date_iso: "2026-02-15T10:00:00Z" },
  ];
  const snapshotIds = sample.map((i) => i.message_id);

  assert.deepEqual(
    sortItems(sample, "Newest", "desc").map((i) => i.message_id),
    [2, 4, 1, 3],
  );
  assert.deepEqual(
    sortItems(sample, "Newest", "asc").map((i) => i.message_id),
    [1, 4, 2, 3],
  );
  assert.deepEqual(
    sortItems(sample, "Name", "asc").map((i) => i.message_id),
    [3, 4, 2, 1], // numeric collation: clip2 before clip10
  );
  assert.deepEqual(
    sortItems(sample, "Name", "desc").map((i) => i.message_id),
    [1, 2, 4, 3],
  );
  assert.deepEqual(
    sortItems(sample, "Size", "desc").map((i) => i.message_id),
    [2, 1, 4, 3],
  );
  assert.deepEqual(
    sortItems(sample, "Size", "asc").map((i) => i.message_id),
    [3, 4, 1, 2],
  );
  assert.deepEqual(
    sortItems(sample, "Type", "asc").map((i) => i.message_id),
    [4, 2, 1, 3], // JPG, MKV, MP4, PDF
  );
  assert.deepEqual(
    sortItems(sample, "Type", "desc").map((i) => i.message_id),
    [3, 1, 2, 4],
  );
  assert.deepEqual(sample.map((i) => i.message_id), snapshotIds, "sortItems must not mutate input");

  // 3. computeRangeSelection handles forward, backward, no-anchor, additive Ctrl+Shift, and missing target.
  const keys = ["1:1", "1:2", "1:3", "1:4", "1:5"];
  assert.deepEqual([...computeRangeSelection(keys, "1:2", "1:4")], ["1:2", "1:3", "1:4"]);
  assert.deepEqual([...computeRangeSelection(keys, "1:4", "1:2")], ["1:2", "1:3", "1:4"]);
  assert.deepEqual([...computeRangeSelection(keys, null, "1:3")], ["1:3"]);
  assert.deepEqual([...computeRangeSelection(keys, "1:99", "1:3")], ["1:3"]);
  assert.deepEqual(
    [
      ...computeRangeSelection(keys, "1:4", "1:5", {
        existing: new Set(["1:1"]),
        additive: true,
      }),
    ],
    ["1:1", "1:4", "1:5"],
  );
  assert.deepEqual([...computeRangeSelection(keys, "1:2", "1:99")], []);

  // 4. Vector MIME icons build clean SVG nodes without innerHTML.
  for (const kind of ["img", "video", "audio", "pdf", "zip", "doc"]) {
    const svg = makeMimeIcon(kind);
    assert.equal(svg.tagName, "SVG");
    assert.equal(svg.getAttribute("aria-hidden"), "true");
    assert.ok(svg.children.length >= 2);
  }

  // 5. applyViewMode ("details" | "grid" | "list" + fallback), Details header aria-sort,
  //    toggleColumnSort, selectAllVisible, and F-01/F-06 column preservation.
  const store = new Map();
  const origStorage = globalThis.localStorage;
  const origQueryAll = document.querySelectorAll;
  const prevViewMode = state.viewMode;
  const prevSort = state.sort;
  const prevSortDir = state.sortDir;
  const prevView = state.view;
  const prevItems = state.items;
  const prevSource = state.source;
  const prevSelection = new Set(state.selection);
  const prevAnchor = state.selectionAnchor;
  const prevTagsByItem = state.tagsByItem;
  const prevDetailsExtra = state.detailsHasExtra;

  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    const detailsBtn = document.createElement("button");
    detailsBtn.dataset.viewMode = "details";
    const gridBtn = document.createElement("button");
    gridBtn.dataset.viewMode = "grid";
    const listBtn = document.createElement("button");
    listBtn.dataset.viewMode = "list";
    document.querySelectorAll = (sel) =>
      sel === ".hb-view [data-view-mode]" ? [detailsBtn, gridBtn, listBtn] : [];

    state.view = { kind: "folder", id: 1, title: "Cinema" };
    state.source = "folder";
    state.items = sample;
    state.tagsByItem = new Map([["-1:2", ["4k"]]]);
    state.sort = "Newest";
    state.sortDir = "desc";

    applyViewMode("invalid-mode");
    assert.equal(state.viewMode, DEFAULT_VIEW);
    assert.equal(detailsBtn.getAttribute("aria-pressed"), "true");
    assert.equal(document.querySelector("#view").classList.contains("view-details"), true);
    assert.equal(document.querySelector("#zoom-slider").getAttribute("aria-label"), "Row density");

    paintItems();
    const head = document.querySelector("#details-head");
    assert.equal(head.hidden, false);
    assert.equal(head.classList.contains("details-has-extra"), true);
    assert.equal(head.children.length, 5); // Name, Type, Size, Date, Tags
    assert.equal(head.children[3].getAttribute("aria-sort"), "descending");

    // Clicking Size sets Size desc; clicking again flips to Size asc.
    toggleColumnSort("Size");
    assert.equal(state.sort, "Size");
    assert.equal(state.sortDir, "desc");
    assert.equal(store.get(SORT_KEY), "Size");
    assert.equal(store.get(SORT_DIR_KEY), "desc");
    assert.equal(formatSortLabel(), "Size ↓");
    assert.equal(document.querySelector("#details-head").children[2].getAttribute("aria-sort"), "descending");

    toggleColumnSort("Size");
    assert.equal(state.sortDir, "asc");
    assert.equal(formatSortLabel(), "Size ↑");
    assert.equal(document.querySelector("#details-head").children[2].getAttribute("aria-sort"), "ascending");

    // Switching to Grid hides #details-head and updates slider aria-label.
    applyViewMode("grid");
    assert.equal(document.querySelector("#details-head").hidden, true);
    assert.equal(document.querySelector("#zoom-slider").getAttribute("aria-label"), "Icon size");

    applyViewMode("list");
    assert.equal(document.querySelector("#details-head").hidden, true);
    assert.equal(document.querySelector("#view").classList.contains("view-list"), true);

    // Switching back to Details restores #details-head without refetching.
    applyViewMode("details");
    assert.equal(document.querySelector("#details-head").hidden, false);

    // Home view keeps #details-head hidden even in Details mode.
    state.view = { kind: "place", id: "home", title: "Home" };
    syncDetailsHeader();
    assert.equal(document.querySelector("#details-head").hidden, true);

    // selectAllVisible and Shift+Click range wiring operate on rendered item tiles.
    state.view = { kind: "folder", id: 1, title: "Cinema" };
    state.selection.clear();
    state.selectionAnchor = null;
    const viewEl = document.querySelector("#view");
    const origViewQsa = viewEl.querySelectorAll;
    const renderedTiles = viewEl.children[0].children;
    viewEl.querySelectorAll = (sel) => {
      if (sel === ".item") return renderedTiles;
      if (sel === ".item.selected") return renderedTiles.filter((t) => t.classList.contains("selected"));
      return [];
    };
    try {
      // Plain click row 1 sets anchor, Shift+Click row 3 selects 1..3, Ctrl+Shift+Click row 0 extends.
      const clickTile = (idx, mods = {}) => {
        for (const fn of renderedTiles[idx].listeners.get("click") || []) fn(mods);
      };
      clickTile(1);
      assert.deepEqual([...state.selection], ["-1:4"]);
      assert.equal(state.selectionAnchor, "-1:4");
      clickTile(3, { shiftKey: true });
      assert.deepEqual([...state.selection], ["-1:4", "-1:1", "-1:2"]);
      assert.equal(state.selectionAnchor, "-1:4");
      clickTile(0, { shiftKey: true, ctrlKey: true });
      assert.deepEqual([...state.selection].sort(), ["-1:1", "-1:2", "-1:3", "-1:4"]);

      // selectAllVisible selects every rendered item tile.
      state.selection.clear();
      state.selectionAnchor = null;
      assert.equal(selectAllVisible(), 4);
      assert.equal(state.selection.size, 4);
      assert.equal(state.selectionAnchor, "-1:3"); // first row under Size asc
    } finally {
      viewEl.querySelectorAll = origViewQsa;
    }
  } finally {
    document.querySelectorAll = origQueryAll;
    globalThis.localStorage = origStorage;
    state.viewMode = prevViewMode;
    state.sort = prevSort;
    state.sortDir = prevSortDir;
    state.view = prevView;
    state.items = prevItems;
    state.source = prevSource;
    state.selection = prevSelection;
    state.selectionAnchor = prevAnchor;
    state.tagsByItem = prevTagsByItem;
    state.detailsHasExtra = prevDetailsExtra;
    syncDetailsHeader({ visible: false });
  }
});

test("multi-selection with Ctrl+Click, Shift+Click, and Ctrl+Shift+Click across files, subfolders, and sidebar tree", async () => {
  const tree = [
    { id: 1, parent_id: null, name: "Media", sort_order: 0 },
    { id: 2, parent_id: 1, name: "Cinema", sort_order: 0 },
    { id: 3, parent_id: 1, name: "Music", sort_order: 1 },
    { id: 4, parent_id: 2, name: "Sci-Fi", sort_order: 0 },
    { id: 5, parent_id: null, name: "Archive", sort_order: 1 },
  ];

  // 1. Hierarchy deduplication & descendant cycle guards.
  assert.deepEqual(topLevelSelectedFolders([1, 2, 4, 5], tree), [1, 5]);
  assert.deepEqual(topLevelSelectedFolders([2, 3, 4], tree), [2, 3]);
  assert.equal(isFolderDescendant(4, 1, tree), true);
  assert.equal(isFolderDescendant(1, 4, tree), false);
  assert.equal(isFolderDescendant(2, 2, tree), true);
  const cyclic = [
    { id: 10, parent_id: 11, name: "A" },
    { id: 11, parent_id: 10, name: "B" },
  ];
  assert.deepEqual(topLevelSelectedFolders([10, 11], cyclic), [10]);
  assert.equal(isFolderDescendant(10, 99, cyclic), false);

  const origFetch = globalThis.fetch;
  const origQueryAll = document.querySelectorAll;
  const viewEl = document.querySelector("#view");
  const origViewQsa = viewEl.querySelectorAll;
  const prevFolders = state.folders;
  const prevView = state.view;
  const prevSource = state.source;
  const prevItems = state.items;
  const prevSort = state.sort;
  const prevSortDir = state.sortDir;

  try {
    // 2. Virtual folder content view: mixed subfolders + files selection with Ctrl+Click,
    //    Shift+Click, Ctrl+Shift+Click, and Ctrl+A.
    state.folders = tree;
    state.collapsedFolders.clear();
    state.view = { kind: "folder", id: 1, title: "Media" };
    state.source = "folder";
    state.sort = "Name";
    state.sortDir = "asc";
    state.items = [
      { chat_id: -1, message_id: 10, file_name: "a.mkv", mime_type: "video/x-matroska", size: 100, date_iso: "2026-01-01" },
      { chat_id: -1, message_id: 11, file_name: "b.mkv", mime_type: "video/x-matroska", size: 200, date_iso: "2026-01-02" },
      { chat_id: -1, message_id: 12, file_name: "c.mkv", mime_type: "video/x-matroska", size: 300, date_iso: "2026-01-03" },
    ];
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    paintItems();

    // Order in #view: [Subfolder Cinema (2), Subfolder Music (3), a.mkv (-1:10), b.mkv (-1:11), c.mkv (-1:12)]
    const tiles = viewEl.children[0].children;
    assert.equal(tiles.length, 5);
    viewEl.querySelectorAll = (sel) => {
      if (sel === ".item") return tiles;
      if (sel === ".item.selected") return tiles.filter((t) => t.classList.contains("selected"));
      return [];
    };
    const clickTile = (idx, mods = {}) => {
      for (const fn of tiles[idx].listeners.get("click") || []) fn(mods);
    };

    // Click subfolder Cinema -> selects folder 2; Shift+Click a.mkv -> range [folder 2, folder 3, -1:10].
    clickTile(0);
    assert.deepEqual([...state.selectedFolders], [2]);
    assert.equal(state.selection.size, 0);
    assert.equal(state.selectionAnchor, "f:2");

    clickTile(2, { shiftKey: true });
    assert.deepEqual([...state.selectedFolders].sort((a, b) => a - b), [2, 3]);
    assert.deepEqual([...state.selection], ["-1:10"]);
    assert.equal(document.querySelector("#status-selection").textContent, "3 selected");

    // Ctrl+Click b.mkv toggles it on and moves anchor to -1:11; Ctrl+Shift+Click c.mkv extends range additively.
    clickTile(3, { ctrlKey: true });
    assert.deepEqual([...state.selection].sort(), ["-1:10", "-1:11"]);
    assert.equal(state.selectionAnchor, "-1:11");

    // Deselect Cinema with Ctrl+Click, then Ctrl+Shift+Click c.mkv from Music anchor:
    clickTile(0, { ctrlKey: true });
    assert.deepEqual([...state.selectedFolders], [3]);
    clickTile(1, { ctrlKey: true }); // toggle Music off -> anchor f:3
    assert.equal(state.selectedFolders.size, 0);
    clickTile(4, { ctrlKey: true, shiftKey: true }); // adds range [Music (3), a.mkv, b.mkv, c.mkv]
    assert.deepEqual([...state.selectedFolders], [3]);
    assert.deepEqual([...state.selection].sort(), ["-1:10", "-1:11", "-1:12"]);
    assert.equal(document.querySelector("#status-selection").textContent, "4 selected");

    // Ctrl+A selects ALL subfolders + files in #view.
    clearContentSelection();
    assert.equal(selectAllVisible(), 5);
    assert.deepEqual([...state.selectedFolders].sort((a, b) => a - b), [2, 3]);
    assert.equal(state.selection.size, 3);
    assert.equal(document.querySelector("#status-selection").textContent, "5 selected");

    // 3. Sidebar folder tree: Ctrl+Click and Ctrl+Shift+Click across root + expanded subfolders
    //    without navigating away, clearing #view selection mutually exclusively.
    await loadFolders(tree, { refreshHome: false });
    const sbRows = document.querySelector("#folders").children;
    assert.deepEqual(
      sbRows.map((r) => Number(r.dataset.folderId)),
      [1, 2, 4, 3, 5],
    );
    document.querySelectorAll = (sel) => (sel === "#folders li[data-folder-id]" ? sbRows : []);

    // Ctrl+Click Cinema (2): does not navigate away from Media (1), clears #view selection.
    onSidebarFolderClick({ ctrlKey: true, preventDefault() {} }, tree[1]);
    assert.equal(state.view.id, 1);
    assert.equal(state.selection.size, 0);
    assert.equal(state.selectedFolders.size, 0);
    assert.deepEqual([...state.sidebarSelectedFolders], [2]);
    assert.equal(hasAnySelection(), true);

    // Ctrl+Shift+Click Music (3): selects visible range [2, 4, 3] (Cinema, Sci-Fi, Music).
    onSidebarFolderClick({ ctrlKey: true, shiftKey: true, preventDefault() {} }, tree[2]);
    assert.deepEqual([...state.sidebarSelectedFolders], [2, 4, 3]);
    assert.equal(document.querySelector("#status-selection").textContent, "3 selected");

    // Ctrl+Click Archive (5): adds disjoint folder 5.
    onSidebarFolderClick({ ctrlKey: true, preventDefault() {} }, tree[4]);
    assert.deepEqual([...state.sidebarSelectedFolders], [2, 4, 3, 5]);
    assert.equal(document.querySelector("#status-selection").textContent, "4 selected");

    // Clicking a content tile clears sidebar multi-selection (mutual exclusion).
    clickTile(0);
    assert.equal(state.sidebarSelectedFolders.size, 0);
    assert.deepEqual([...state.selectedFolders], [2]);

    // 4. Bulk moveFoldersTo deduplicates nested subfolders, skips self/descendant targets, and records single Undo.
    clearHistory();
    const moves = [];
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      if (method === "PATCH" && url.includes("/move")) {
        moves.push({ url, body: JSON.parse(opts.body) });
        return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
      }
      if (method === "GET" && url === "/api/v1/folders") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(tree) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    // Moving [2 (Cinema), 4 (Sci-Fi, child of 2), 3 (Music)] into Archive (5) moves only top-level [2, 3].
    const moved = await moveFoldersTo([2, 4, 3], 5, { surface: "sidebar" });
    assert.equal(moved, 2);
    assert.deepEqual(
      moves.map((m) => [m.url, m.body.parent_id]),
      [
        ["/api/v1/folders/2/move", 5],
        ["/api/v1/folders/3/move", 5],
      ],
    );
    assert.deepEqual(historySizes(), { undo: 1, redo: 0 });
    moves.length = 0;
    await undoLast();
    assert.deepEqual(
      moves.map((m) => [m.url, m.body.parent_id]),
      [
        ["/api/v1/folders/3/move", 1],
        ["/api/v1/folders/2/move", 1],
      ],
    );
    // Moving [1 (Media)] into its own descendant [4 (Sci-Fi)] is safely rejected (0 API calls).
    moves.length = 0;
    assert.equal(await moveFoldersTo([1], 4), 0);
    assert.equal(moves.length, 0);
  } finally {
    clearHistory();
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    state.sidebarSelectionAnchor = null;
    document.querySelectorAll = origQueryAll;
    viewEl.querySelectorAll = origViewQsa;
    globalThis.fetch = origFetch;
    state.folders = prevFolders;
    state.view = prevView;
    state.source = prevSource;
    state.items = prevItems;
    state.sort = prevSort;
    state.sortDir = prevSortDir;
  }
});

test("Phase 0-3 audit regressions: ancestor collapse, Home status bar, filter selection pruning, mixed drag, and viewSize=0", async () => {
  // 1. parseViewSize preserves persisted compact size "0" instead of falling back to 2.
  assert.equal(parseViewSize("0"), 0);
  assert.equal(parseViewSize(0), 0);
  assert.equal(parseViewSize("3"), 3);
  assert.equal(parseViewSize(""), 2);
  assert.equal(parseViewSize(null), 2);
  assert.equal(parseViewSize("bad"), 2);

  const tree = [
    { id: 1, parent_id: null, name: "Media", sort_order: 0 },
    { id: 2, parent_id: 1, name: "Cinema", sort_order: 0 },
    { id: 3, parent_id: 2, name: "Sci-Fi", sort_order: 0 },
    { id: 4, parent_id: null, name: "Archive", sort_order: 1 },
  ];
  const origFetch = globalThis.fetch;
  const origStorage = globalThis.localStorage;
  const origQueryAll = document.querySelectorAll;
  const viewEl = document.querySelector("#view");
  const origViewQsa = viewEl.querySelectorAll;
  const prevFolders = state.folders;
  const prevView = state.view;
  const prevSource = state.source;
  const prevItems = state.items;
  const prevFilters = state.filters;
  const prevCollapsed = new Set(state.collapsedFolders);

  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    state.folders = tree;
    state.collapsedFolders.clear();
    state.view = { kind: "folder", id: 3, title: "Sci-Fi" };
    await loadFolders(tree, { refreshHome: false });

    // 2. Collapsing an ancestor of the currently open subfolder stays collapsed (not re-expanded),
    //    and prunes hidden selected descendants from sidebarSelectedFolders.
    state.sidebarSelectedFolders = new Set([2, 3]);
    state.sidebarSelectionAnchor = 3;
    assert.equal(toggleFolderCollapsed(1), true);
    assert.equal(state.collapsedFolders.has(1), true);
    assert.deepEqual(
      document.querySelector("#folders").children.map((r) => Number(r.dataset.folderId)),
      [1, 4],
    );
    assert.equal(state.sidebarSelectedFolders.size, 0);
    assert.equal(state.sidebarSelectionAnchor, null);
    assert.equal(document.querySelector("#status-selection").hidden, true);

    // Reloading folders respects the user's manual collapse of an ancestor.
    await loadFolders(tree, { refreshHome: false });
    assert.equal(state.collapsedFolders.has(1), true);

    // Explicitly navigating to a nested folder auto-expands its collapsed ancestors and sets anchor.
    globalThis.fetch = async (url) => {
      if (url.startsWith("/api/v1/folders/3")) {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"folder_id":3,"items":[],"missing":[]}' };
      }
      if (url === "/api/v1/folders/stats") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"folders":[]}' };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
    };
    navigate({ kind: "folder", id: 3, title: "Sci-Fi" }, false);
    assert.equal(state.collapsedFolders.has(1), false);
    assert.equal(state.sidebarSelectionAnchor, 3);
    const pbBtns = document.querySelector("#pathbar").children.filter((c) => c.className.includes("path-btn"));
    assert.equal(pbBtns.at(-1).getAttribute("aria-current"), "page");

    // 3. Ctrl+Clicking and deselecting a sidebar folder on Home preserves "N nodes" / "M links".
    state.view = { kind: "place", id: "home", title: "Home" };
    document.querySelector("#status-count").textContent = "5 nodes";
    document.querySelector("#status-size").textContent = "3 links";
    const sbRows = document.querySelector("#folders").children;
    document.querySelectorAll = (sel) => (sel === "#folders li[data-folder-id]" ? sbRows : []);
    onSidebarFolderClick({ ctrlKey: true, preventDefault() {} }, tree[1]);
    assert.equal(document.querySelector("#status-count").textContent, "5 nodes");
    assert.equal(document.querySelector("#status-size").textContent, "3 links");
    assert.equal(document.querySelector("#status-selection").textContent, "1 selected");
    clearSidebarSelection();
    assert.equal(document.querySelector("#status-selection").hidden, true);
    assert.equal(document.querySelector("#status-count").textContent, "5 nodes");
    assert.equal(document.querySelector("#status-size").textContent, "3 links");

    // Drag-drop moveFoldersTo (surface=null) on a non-folder view clears sidebar selection and status.
    state.view = { kind: "chat", id: -1001, title: "Movies" };
    document.querySelector("#status-count").textContent = "12 items";
    onSidebarFolderClick({ ctrlKey: true, preventDefault() {} }, tree[1]);
    assert.equal(document.querySelector("#status-selection").textContent, "1 selected");
    globalThis.fetch = async (url, opts) => {
      if ((opts?.method || "GET") === "GET" && url === "/api/v1/folders") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(tree) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    await moveFoldersTo([2], 4);
    assert.equal(state.sidebarSelectedFolders.size, 0);
    assert.equal(document.querySelector("#status-selection").hidden, true);
    assert.equal(document.querySelector("#status-count").textContent, "12 items");

    // 4. paintItems prunes selections hidden by filters and mixed drag uses effectAllowed="copyMove".
    document.querySelectorAll = origQueryAll;
    state.view = { kind: "folder", id: 1, title: "Media" };
    state.source = "folder";
    state.filters = { kind: "", minMB: null, maxMB: null, tags: [] };
    state.items = [
      { chat_id: -1, message_id: 10, file_name: "clip.mp4", mime_type: "video/mp4", size: 100, date_iso: "2026-01-01" },
      { chat_id: -1, message_id: 11, file_name: "pic.jpg", mime_type: "image/jpeg", size: 50, date_iso: "2026-01-02" },
    ];
    state.selection = new Set(["-1:10", "-1:11"]);
    state.selectedFolders = new Set([2]);
    state.selectionAnchor = "-1:11";
    paintItems();

    // Mixed drag started from a file tile sets effectAllowed="copyMove" so move drop targets accept it.
    const rendered = viewEl.children[0].children;
    const fileTile = rendered.find((el) => el.dataset.messageId === 10);
    const dtData = new Map();
    const dt = {
      effectAllowed: "",
      setData: (k, v) => dtData.set(k, v),
    };
    for (const fn of fileTile.listeners.get("dragstart") || []) {
      fn({ dataTransfer: dt, stopPropagation() {} });
    }
    assert.equal(dt.effectAllowed, "copyMove");
    assert.ok(dtData.has("application/json"));
    assert.ok(dtData.has("text/x-folder"));

    // Filtering to video prunes hidden image (-1:11) from selection and resets stale anchor.
    state.filters = { kind: "video", minMB: null, maxMB: null, tags: [] };
    paintItems();
    assert.deepEqual([...state.selection], ["-1:10"]);
    assert.deepEqual([...state.selectedFolders], [2]);
    assert.equal(state.selectionAnchor, null);
    assert.equal(document.querySelector("#status-selection").textContent, "2 selected");

    // Filtering to audio hides all items -> prunes file selection cleanly.
    state.filters = { kind: "audio", minMB: null, maxMB: null, tags: [] };
    paintItems();
    assert.equal(state.selection.size, 0);
    assert.deepEqual([...state.selectedFolders], [2]);
  } finally {
    clearHistory();
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    state.sidebarSelectionAnchor = null;
    document.querySelectorAll = origQueryAll;
    viewEl.querySelectorAll = origViewQsa;
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    state.folders = prevFolders;
    state.view = prevView;
    state.source = prevSource;
    state.items = prevItems;
    state.filters = prevFilters;
    state.collapsedFolders = prevCollapsed;
  }
});

test("Phase 4 Details Inspector summary, layout/persistence, lock/logout teardown, and Space Quick Look", async () => {
  // 1. canQuickLook checks images, videos, MKV/AVI, audio, PDF, and rejects binaries/null.
  assert.equal(canQuickLook({ mime_type: "image/png", file_name: "pic.png" }), true);
  assert.equal(canQuickLook({ mime_type: "video/mp4", file_name: "clip.mp4" }), true);
  assert.equal(canQuickLook({ mime_type: "video/x-matroska", file_name: "movie.mkv" }), true);
  assert.equal(canQuickLook({ mime_type: "application/octet-stream", file_name: "clip.avi" }), true);
  assert.equal(canQuickLook({ mime_type: "audio/mpeg", file_name: "track.mp3" }), true);
  assert.equal(canQuickLook({ mime_type: "application/pdf", file_name: "doc.pdf" }), true);
  assert.equal(canQuickLook({ mime_type: "application/zip", file_name: "archive.zip" }), false);
  assert.equal(canQuickLook({ mime_type: "application/octet-stream", file_name: "data.bin" }), false);
  assert.equal(canQuickLook(null), false);

  const store = new Map();
  const origStorage = globalThis.localStorage;
  const origFetch = globalThis.fetch;
  const origQuerySelector = document.querySelector;
  const prevView = state.view;
  const prevSource = state.source;
  const prevItems = state.items;
  const prevFolders = state.folders;
  const prevDialogs = state.dialogs;
  const prevTagsByItem = state.tagsByItem;
  const prevSearchFolders = state.searchFolders;
  const prevExternalPlayers = state.externalPlayers;
  const prevInspectorOpen = state.inspectorOpen;
  const prevShownCount = state.shownCount;
  const prevShownFolders = state.shownFolders;
  const prevShownBytes = state.shownBytes;

  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    state.locked = false;
    state.dialogs = [{ chat_id: -1001, title: "Movies" }];
    state.folders = [
      { id: 1, parent_id: null, name: "Cinema", color: "#41d3da", upload_chat_id: -1001, sort_order: 0 },
      { id: 2, parent_id: 1, name: "Sci-Fi", color: "#7aa2f7", upload_chat_id: null, sort_order: 0 },
    ];
    const videoMsg = {
      chat_id: -1001,
      message_id: 101,
      file_name: "dune.mkv",
      mime_type: "video/x-matroska",
      size: 2048,
      date_iso: "2026-03-10T14:22:00+00:00",
      text: "Long caption ".repeat(20).trim(),
      has_thumb: true,
    };
    const imgMsg = {
      chat_id: -1001,
      message_id: 102,
      file_name: "poster.jpg",
      mime_type: "image/jpeg",
      size: 512,
      date_iso: "2026-03-11T09:00:00+00:00",
      has_thumb: false,
    };
    const zipMsg = {
      chat_id: -1001,
      message_id: 103,
      file_name: "subtitles.zip",
      mime_type: "application/zip",
      size: 256,
      date_iso: "2026-03-12T08:00:00+00:00",
      has_thumb: false,
    };

    // 2. summarizeSelectionForInspector across all 5 cases (+ single folder).
    state.view = { kind: "place", id: "home", title: "Home" };
    assert.deepEqual(summarizeSelectionForInspector(state), { kind: "home", hidden: true });

    state.view = { kind: "place", id: "search", title: "Search" };
    state.source = "search";
    state.items = [videoMsg, imgMsg, zipMsg];
    state.searchFolders = new Map([["-1001:101", [2]]]);
    state.tagsByItem = new Map([["-1001:101", ["4k"]]]);
    state.externalPlayers = { vlc: true, frame: false, mpv: true, iina: false };
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    state.selection.add("-1001:101");

    const single = summarizeSelectionForInspector(state);
    assert.equal(single.kind, "file");
    assert.equal(single.name, "dune.mkv");
    assert.equal(single.channelLabel, "Movies");
    assert.equal(single.isVideo, true);
    assert.deepEqual(single.externalPlayers, ["vlc", "mpv"]);
    assert.deepEqual(single.folders.map((f) => f.id), [2]);
    assert.deepEqual(single.tags, ["4k"]);
    assert.equal(single.dateText, "2026-03-10 14:22 UTC");

    // Multi-selection tallies total bytes and MIME breakdown (including mixed folders).
    state.selection.add("-1001:102");
    state.selection.add("-1001:103");
    state.selectedFolders.add(2);
    const multi = summarizeSelectionForInspector(state);
    assert.equal(multi.kind, "multi");
    assert.equal(multi.count, 4);
    assert.equal(multi.fileCount, 3);
    assert.equal(multi.folderCount, 1);
    assert.equal(multi.totalBytes, 2048 + 512 + 256);
    assert.deepEqual(multi.breakdown, { video: 1, image: 1, audio: 0, doc: 1, folder: 1 });

    // Single selected subfolder resolves inherited upload channel cleanly.
    state.selection.clear();
    const folderSel = summarizeSelectionForInspector(state);
    assert.equal(folderSel.kind, "folder");
    assert.equal(folderSel.name, "Sci-Fi");
    assert.equal(folderSel.parentPath, "Cinema");
    assert.equal(folderSel.uploadChannelLabel, "Movies (inherited)");

    // Local Downloads file summary.
    clearContentSelection({ notify: false });
    state.view = { kind: "place", id: "downloads", title: "Downloads" };
    state.source = "downloads";
    state.items = [{ name: "report.pdf", file_name: "report.pdf", mime_type: "application/pdf", size: 4096, mtime_iso: "2026-04-01T12:00:00Z" }];
    state.selectedLocalFile = "report.pdf";
    const localSummary = summarizeSelectionForInspector(state);
    assert.equal(localSummary.kind, "local-file");
    assert.equal(localSummary.name, "report.pdf");
    assert.equal(localSummary.typeCode, "PDF");

    // Empty selection in folder view returns context summary.
    state.selectedLocalFile = null;
    state.view = { kind: "folder", id: 2, title: "Sci-Fi" };
    state.source = "folder";
    state.shownCount = 3;
    state.shownFolders = 0;
    state.shownBytes = 2816;
    const ctx = summarizeSelectionForInspector(state);
    assert.equal(ctx.kind, "context");
    assert.equal(ctx.typeLabel, "Bookmark folder");
    assert.equal(ctx.uploadChannelLabel, "Movies (inherited)");
    assert.equal(ctx.fileCount, 3);

    // 3. toggleInspector persists preference, renders DOM without innerHTML, hides on Home.
    state.inspectorOpen = false;
    applyInspectorLayout();
    assert.equal(document.querySelector("#inspector").hidden, true);
    assert.equal(document.querySelector("#toggle-inspector").getAttribute("aria-expanded"), "false");

    state.items = [videoMsg];
    state.selection.add("-1001:101");
    assert.equal(toggleInspector(true), true);
    assert.equal(store.get(INSPECTOR_OPEN_KEY), "1");
    assert.equal(document.querySelector("#inspector").hidden, false);
    assert.equal(document.querySelector("#toggle-inspector").getAttribute("aria-expanded"), "true");
    assert.ok(document.querySelector("#inspector").children.length >= 4);

    // Switching to Home hides #inspector automatically and disables #toggle-inspector.
    state.view = { kind: "place", id: "home", title: "Home" };
    renderInspector();
    assert.equal(document.querySelector("#inspector").hidden, true);
    assert.equal(document.querySelector("#toggle-inspector").disabled, true);

    // Back to folder view restores inspector while open.
    state.view = { kind: "folder", id: 2, title: "Sci-Fi" };
    renderInspector();
    assert.equal(document.querySelector("#inspector").hidden, false);
    assert.equal(document.querySelector("#toggle-inspector").disabled, false);

    // 4. lockApp and onLogout wipe #inspector DOM immediately (CR-015).
    state.passcodeSet = true;
    state.locked = false;
    lockApp();
    assert.equal(document.querySelector("#inspector").hidden, true);
    assert.equal(document.querySelector("#inspector").children.length, 0);
    state.locked = false;
    state.passcodeSet = false;

    renderInspector();
    assert.ok(document.querySelector("#inspector").children.length > 0);
    document.querySelector = (sel) => (sel === "#auth-bg" ? null : origQuerySelector(sel));
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/auth/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"state":"logged_out"}' };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    await onLogout();
    document.querySelector = origQuerySelector;
    assert.equal(document.querySelector("#inspector").hidden, true);
    assert.equal(document.querySelector("#inspector").children.length, 0);
    assert.equal(state.selectedLocalFile, null);

    // 5. Space Quick Look opens/closes #viewer safely without hijacking <video>/<audio>/buttons/inputs.
    for (const sel of ["#modal-root", "#security-modal", "#about-modal", "#health-modal", "#viewer", "#context-menu", "#context-submenu"]) {
      document.querySelector(sel).hidden = true;
    }
    state.view = { kind: "folder", id: 2, title: "Sci-Fi" };
    state.source = "folder";
    state.items = [imgMsg, zipMsg];
    state.selection = new Set(["-1001:102"]);
    state.selectedFolders.clear();
    state.sidebarSelectedFolders.clear();

    let prevented = false;
    const viewTarget = new FakeElement("div");
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: viewTarget, preventDefault: () => { prevented = true; } }),
      true,
    );
    assert.equal(prevented, true);
    assert.equal(document.querySelector("#viewer").hidden, false);

    // When viewer is open, Space on <video>, <audio>, or <button> is NOT intercepted.
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: new FakeElement("video"), preventDefault() {} }),
      false,
    );
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: new FakeElement("audio"), preventDefault() {} }),
      false,
    );
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: new FakeElement("button"), preventDefault() {} }),
      false,
    );
    assert.equal(document.querySelector("#viewer").hidden, false);

    // Space on non-interactive target closes viewer.
    globalThis.fetch = async () => ({ ok: true, status: 204, statusText: "No Content", text: async () => "" });
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: viewTarget, preventDefault() {} }),
      true,
    );
    assert.equal(document.querySelector("#viewer").hidden, true);

    // Non-viewable .zip, focused input, repeat event, or Home view are never intercepted.
    state.selection = new Set(["-1001:103"]);
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: viewTarget, preventDefault() {} }),
      false,
    );
    state.selection = new Set(["-1001:102"]);
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: new FakeElement("input"), preventDefault() {} }),
      false,
    );
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: viewTarget, repeat: true, preventDefault() {} }),
      false,
    );
    state.view = { kind: "place", id: "home", title: "Home" };
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: viewTarget, preventDefault() {} }),
      false,
    );
  } finally {
    closeViewer({ reset: false });
    clearInspector();
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    document.querySelector = origQuerySelector;
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    state.view = prevView;
    state.source = prevSource;
    state.items = prevItems;
    state.folders = prevFolders;
    state.dialogs = prevDialogs;
    state.tagsByItem = prevTagsByItem;
    state.searchFolders = prevSearchFolders;
    state.externalPlayers = prevExternalPlayers;
    state.inspectorOpen = prevInspectorOpen;
    state.shownCount = prevShownCount;
    state.shownFolders = prevShownFolders;
    state.shownBytes = prevShownBytes;
    applyInspectorLayout();
  }
});

test("Phase 5 tabbed Preferences modal, deep-link on Key missing, and validation tab routing", async () => {
  const origQueryAll = document.querySelectorAll;
  const origFetch = globalThis.fetch;
  const prevSyncStatus = state.syncStatus;
  const prevSyncEnabled = state.syncEnabled;
  const prevDialogs = state.dialogs;
  const prevSaved = state.savedMessages;
  const prevHidden = state.hiddenChannels;

  const tabs = PREF_TABS.map((name) => {
    const btn = document.createElement("button");
    btn.id = `pref-tab-${name}`;
    btn.dataset.prefTab = name;
    return btn;
  });
  const panels = PREF_TABS.map((name) => {
    const panel = document.createElement("div");
    panel.id = `pref-panel-${name}`;
    panel.dataset.prefPanel = name;
    return panel;
  });
  document.querySelectorAll = (sel) => {
    if (sel === "#security-modal [data-pref-tab]") return tabs;
    if (sel === "#security-modal [data-pref-panel]") return panels;
    return [];
  };

  try {
    // 1. selectPreferencesTab updates active class, aria-selected, tabindex, and panel hidden.
    assert.equal(selectPreferencesTab("sync"), "sync");
    assert.equal(getActivePreferencesTab(), "sync");
    for (const btn of tabs) {
      const isSync = btn.dataset.prefTab === "sync";
      assert.equal(btn.classList.contains("active"), isSync);
      assert.equal(btn.getAttribute("aria-selected"), String(isSync));
      assert.equal(btn.getAttribute("tabindex"), isSync ? "0" : "-1");
    }
    for (const panel of panels) {
      assert.equal(panel.hidden, panel.dataset.prefPanel !== "sync");
    }

    // Invalid tab name falls back cleanly to "security".
    assert.equal(selectPreferencesTab("unknown-tab"), "security");
    assert.equal(getActivePreferencesTab(), "security");
    assert.equal(panels.find((p) => p.dataset.prefPanel === "security").hidden, false);
    assert.equal(panels.find((p) => p.dataset.prefPanel === "sync").hidden, true);

    // 2. openSecurityModal({ tab: "sync" }) opens directly on the Folder Sync panel,
    //    and default openSecurityModal() opens "security".
    const mockSyncStatus = {
      enabled: true,
      device_id: "d1",
      device_name: "PC",
      epoch: 1,
      high_watermark: 10,
      pending_ops: 0,
      last_synced_at: null,
      chat_id: -100555,
      warn_threshold: 100,
      encrypted: true,
      has_passphrase: false,
      auto_gc_supported: true,
      auto_gc_enabled: true,
      managed_chat_id: -100555,
    };
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/security/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"passcode_set":false,"lock_timeout_minutes":0}' };
      }
      if (url === "/api/v1/settings/auth-persistence") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"days":30,"last_login_iso":null}' };
      }
      if (url === "/api/v1/settings/storage-limit") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"limit_bytes":0}' };
      }
      if (url === "/api/v1/settings/storage-usage") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"used_bytes":0,"limit_bytes":0,"over":false,"low":false}' };
      }
      if (url === "/api/v1/settings/preferred-player") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"player":"builtin","available":{"vlc":false,"frame":false,"mpv":false,"iina":false}}' };
      }
      if (url === "/api/v1/settings/auto-mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false}' };
      }
      if (url === "/api/v1/mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"available":false,"mounted":false,"mountpoint":null}' };
      }
      if (url === "/api/v1/sync/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(mockSyncStatus) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };

    await openSecurityModal({ tab: "sync" });
    assert.equal(document.querySelector("#security-modal").hidden, false);
    assert.equal(getActivePreferencesTab(), "sync");
    assert.equal(panels.find((p) => p.dataset.prefPanel === "sync").hidden, false);

    closeSecurityModal();
    await openSecurityModal();
    assert.equal(getActivePreferencesTab(), "security");
    assert.equal(panels.find((p) => p.dataset.prefPanel === "security").hidden, false);

    // 3. Clicking #sync-btn (syncNow) in Key missing state deep-links directly to "sync" tab.
    closeSecurityModal();
    state.locked = false;
    state.syncEnabled = true;
    state.syncStatus = mockSyncStatus;
    await syncNow({ silent: false });
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(document.querySelector("#security-modal").hidden, false);
    assert.equal(getActivePreferencesTab(), "sync");

    // 4. Validation errors in onSaveSecurity switch to the offending tab and surface #sec-error.
    selectPreferencesTab("playback");
    document.querySelector("#sec-login-days").value = "999";
    document.querySelector("#sec-storage-limit").value = "0";
    await onSaveSecurity();
    assert.equal(getActivePreferencesTab(), "security");
    assert.equal(document.querySelector("#sec-error").hidden, false);

    selectPreferencesTab("playback");
    document.querySelector("#sec-login-days").value = "30";
    document.querySelector("#sec-storage-limit").value = "-5";
    await onSaveSecurity();
    assert.equal(getActivePreferencesTab(), "storage");
    assert.equal(document.querySelector("#sec-error").hidden, false);

    // 5. Key missing during saveSyncSettings keeps modal open and switches directly to "sync" tab.
    selectPreferencesTab("security");
    document.querySelector("#sec-login-days").value = "30";
    document.querySelector("#sec-storage-limit").value = "0";
    document.querySelector("#sec-sync-enabled").checked = true;
    document.querySelector("#sec-sync-device").value = "PC";
    document.querySelector("#sec-sync-channel").value = "-100555";
    document.querySelector("#sec-sync-warn").value = "100";
    state.dialogs = [{ chat_id: -100555, title: "Corbula Sync" }];
    state.hiddenChannels = new Set([-100555]);
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      if (method === "PUT" && url === "/api/v1/settings/storage-limit") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"limit_bytes":0}' };
      }
      if (method === "PUT" && url === "/api/v1/settings/preferred-player") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"player":"builtin","available":{"vlc":false,"frame":false,"mpv":false,"iina":false}}' };
      }
      if (method === "PUT" && url === "/api/v1/settings/auto-mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false}' };
      }
      if (method === "PUT" && url === "/api/v1/sync/settings") {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(mockSyncStatus) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    await onSaveSecurity();
    assert.equal(document.querySelector("#security-modal").hidden, false);
    assert.equal(getActivePreferencesTab(), "sync");
    assert.equal(document.querySelector("#sec-error").hidden, false);
    assert.match(document.querySelector("#sec-error").textContent, /passphrase/i);

    // 6. closeSecurityModal clears #sec-error, and lock mid-open prevents stale modal display.
    closeSecurityModal();
    assert.equal(document.querySelector("#sec-error").hidden, true);
    let releaseLockCheck;
    const lockGate = new Promise((r) => {
      releaseLockCheck = r;
    });
    globalThis.fetch = async () => {
      await lockGate;
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    const pendingOpen = openSecurityModal({ tab: "sync" });
    state.locked = true;
    releaseLockCheck();
    await pendingOpen;
    assert.equal(document.querySelector("#security-modal").hidden, true);
    state.locked = false;
  } finally {
    closeSecurityModal();
    document.querySelectorAll = origQueryAll;
    globalThis.fetch = origFetch;
    state.syncStatus = prevSyncStatus;
    state.syncEnabled = prevSyncEnabled;
    state.dialogs = prevDialogs;
    state.savedMessages = prevSaved;
    state.hiddenChannels = prevHidden;
  }
});

test("Phase 6 accessibility, layered Escape (CR-020), keyboard sidebar tree, Inspector close, and Search Map lookup", async () => {
  const origFetch = globalThis.fetch;
  const origQueryAll = document.querySelectorAll;
  const origStorage = globalThis.localStorage;
  const prevView = state.view;
  const prevFolders = state.folders;
  const prevItems = state.items;
  const prevSelection = new Set(state.selection);
  const prevInspectorOpen = state.inspectorOpen;
  const prevCollapsedFolders = new Set(state.collapsedFolders);

  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    // 1. Layered Escape closes confirmation #modal-root without closing #security-modal underneath,
    //    and never calls /streams/reset when #viewer is already closed (CR-020).
    const calls = [];
    globalThis.fetch = async (url, opts) => {
      calls.push(`${opts?.method || "GET"} ${url}`);
      return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
    };
    for (const sel of [
      "#modal-root",
      "#security-modal",
      "#about-modal",
      "#health-modal",
      "#viewer",
      "#context-menu",
      "#context-submenu",
    ]) {
      document.querySelector(sel).hidden = true;
    }
    document.querySelectorAll = () => [];

    document.querySelector("#security-modal").hidden = false;
    document.querySelector("#modal-root").hidden = false;
    assert.equal(handleEscapeKey(), true);
    assert.equal(document.querySelector("#modal-root").hidden, true);
    assert.equal(document.querySelector("#security-modal").hidden, false);

    assert.equal(handleEscapeKey(), true);
    assert.equal(document.querySelector("#security-modal").hidden, true);
    assert.equal(calls.includes("POST /api/v1/media/streams/reset"), false);

    // When no overlay/popover is open, Escape clears active selection without resetting streams.
    state.selection = new Set(["-1001:10"]);
    assert.equal(handleEscapeKey(), true);
    assert.equal(state.selection.size, 0);
    assert.equal(calls.includes("POST /api/v1/media/streams/reset"), false);

    // 2. Space Quick Look ignores focused sidebar rows (.sb-list li).
    state.view = { kind: "folder", id: 1, title: "Media" };
    state.source = "folder";
    state.items = [
      { chat_id: -1001, message_id: 10, file_name: "pic.jpg", mime_type: "image/jpeg" },
    ];
    state.selection = new Set(["-1001:10"]);
    state.selectedFolders.clear();
    state.sidebarSelectedFolders.clear();
    const sbList = new FakeElement("ul");
    sbList.className = "sb-list";
    const sbRow = new FakeElement("li");
    sbList.appendChild(sbRow);
    assert.equal(
      handleQuickLookKey({ key: " ", code: "Space", target: sbRow, preventDefault() {} }),
      false,
    );

    // 3. Sidebar folder tree rows are keyboard-focusable and support ArrowLeft/ArrowRight collapse/expand.
    const tree = [
      { id: 1, parent_id: null, name: "Media", sort_order: 0 },
      { id: 2, parent_id: 1, name: "Cinema", sort_order: 0 },
    ];
    state.folders = tree;
    state.collapsedFolders.clear();
    await loadFolders(tree, { refreshHome: false });
    const rows = document.querySelector("#folders").children;
    assert.equal(rows[0].getAttribute("tabindex"), "0");
    assert.equal(rows.length, 2);
    for (const fn of rows[0].listeners.get("keydown") || []) {
      fn({ key: "ArrowLeft", target: rows[0], preventDefault() {} });
    }
    assert.equal(state.collapsedFolders.has(1), true);
    assert.equal(document.querySelector("#folders").children.length, 1);
    const collapsedRow = document.querySelector("#folders").children[0];
    for (const fn of collapsedRow.listeners.get("keydown") || []) {
      fn({ key: "ArrowRight", target: collapsedRow, preventDefault() {} });
    }
    assert.equal(state.collapsedFolders.has(1), false);
    assert.equal(document.querySelector("#folders").children.length, 2);

    // 4. foldersForSearchItem works identically with a prebuilt Map fast-path.
    state.searchFolders = new Map([["-1001:10", [1, 2, 1, 999]]]);
    const map = new Map(tree.map((f) => [f.id, f]));
    assert.deepEqual(
      foldersForSearchItem({ chat_id: -1001, message_id: 10 }, map).map((f) => f.id),
      [1, 2],
    );

    // 5. Inspector header includes an accessible close button wired to toggleInspector(false).
    state.locked = false;
    toggleInspector(true);
    assert.equal(document.querySelector("#inspector").hidden, false);
    const inspHead = document.querySelector("#inspector").children[0];
    const inspRight = inspHead.children.at(-1);
    const closeBtn = inspRight.children.find((c) => c.className === "insp-close");
    assert.ok(closeBtn, "inspector header must include a close button");
    assert.equal(closeBtn.getAttribute("aria-label"), "Close inspector");
    for (const fn of closeBtn.listeners.get("click") || []) fn();
    assert.equal(state.inspectorOpen, false);
    assert.equal(document.querySelector("#inspector").hidden, true);
  } finally {
    clearInspector();
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    document.querySelectorAll = origQueryAll;
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    state.view = prevView;
    state.folders = prevFolders;
    state.items = prevItems;
    state.selection = prevSelection;
    state.inspectorOpen = prevInspectorOpen;
    state.collapsedFolders = prevCollapsedFolders;
    applyInspectorLayout();
  }
});

test("Phases 4-7 audit regressions: modal focus targets, caption wrapper, Enter repeat, broken inspector refresh, grid ARIA, and openSecurityModal race", async () => {
  const origFetch = globalThis.fetch;
  const origQuerySelector = document.querySelector;
  const origQueryAll = document.querySelectorAll;
  const origStorage = globalThis.localStorage;
  const prevView = state.view;
  const prevSource = state.source;
  const prevFolders = state.folders;
  const prevItems = state.items;
  const prevMissing = state.missingItems;
  const prevSelection = new Set(state.selection);
  const prevSelectedFolders = new Set(state.selectedFolders);
  const prevInspectorOpen = state.inspectorOpen;
  const prevViewMode = state.viewMode;
  const prevLocked = state.locked;

  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  try {
    // 1. openHealthModal() and showAbout() focus button[data-*-dismiss] (not .modal-backdrop),
    //    and showAbout() aborts cleanly when locked mid-request.
    let healthCloseFocused = false;
    let aboutCloseFocused = false;
    document.querySelector("#health-modal button[data-health-dismiss]").focus = () => {
      healthCloseFocused = true;
    };
    document.querySelector("#about-modal button[data-about-dismiss]").focus = () => {
      aboutCloseFocused = true;
    };
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/meta") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"name":"Corbula","version":"1.0.0"}' };
      }
      return {
        ok: true,
        status: 200,
        statusText: "OK",
        text: async () => JSON.stringify({
          version: "1.0.0",
          python_version: "3.11",
          platform: "Windows",
          cryptg_available: true,
          ffmpeg: { available: true, version: "7.0" },
          players: { preferred: "builtin", available: {}, detected: [] },
          mount: { available: false, mounted: false, auto_mount: false },
          flood_gate: { active: false, wait_seconds: 0 },
          thumbnail_cache: { files: 0, bytes: 0, max_bytes: 0 },
          logs: { exists: false, files: 0, total_bytes: 0 },
          database: { bytes: 0 },
        }),
      };
    };
    state.locked = false;
    await openHealthModal();
    await showAbout();
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(healthCloseFocused, true);
    assert.equal(aboutCloseFocused, true);
    closeHealthModal();
    document.querySelector("#about-modal").hidden = true;

    let releaseMeta;
    const metaGate = new Promise((r) => { releaseMeta = r; });
    globalThis.fetch = async () => {
      await metaGate;
      return { ok: true, status: 200, statusText: "OK", text: async () => '{"name":"Corbula","version":"1.0.0"}' };
    };
    const pendingAbout = showAbout();
    state.locked = true;
    releaseMeta();
    await pendingAbout;
    assert.equal(document.querySelector("#about-modal").hidden, true);
    state.locked = false;

    // 2. cleanupBrokenItems() refreshes an open Inspector even when valid media remains.
    state.folders = [{ id: 1, parent_id: null, name: "Media", sort_order: 0 }];
    state.view = { kind: "folder", id: 1, title: "Media" };
    state.source = "folder";
    state.items = [
      { chat_id: -1001, message_id: 10, file_name: "movie.mkv", mime_type: "video/x-matroska", size: 1000 },
    ];
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    setFolderMissing([{ id: 7, chat_id: -1001, message_id: 99 }]);
    toggleInspector(true);
    const hasBrokenRow = () => {
      const texts = [];
      const walk = (n) => {
        if (!n) return;
        if (typeof n.textContent === "string" && n.textContent) texts.push(n.textContent);
        for (const c of n.children || []) walk(c);
      };
      walk(document.querySelector("#inspector"));
      return texts.includes("Broken");
    };
    assert.equal(hasBrokenRow(), true);
    globalThis.fetch = async () => ({ ok: true, status: 204, statusText: "No Content", text: async () => "" });
    await cleanupBrokenItems();
    assert.equal(hasBrokenRow(), false);

    // 3. Long caption in Inspector clamps the inner .insp-caption-text span (not the padded box).
    state.items = [
      {
        chat_id: -1001,
        message_id: 10,
        file_name: "note.jpg",
        mime_type: "image/jpeg",
        size: 1000,
        text: "Long caption line ".repeat(20).trim(),
      },
    ];
    state.selection = new Set(["-1001:10"]);
    renderInspector();
    const capSec = document.querySelector("#inspector").children.find((el) =>
      el.children?.some((c) => c.className === "insp-caption"),
    );
    assert.ok(capSec, "expected Caption section");
    const capBox = capSec.children.find((c) => c.className === "insp-caption");
    const capText = capBox.children.find((c) => c.className === "insp-caption-text");
    const capToggle = capSec.children.find((c) => c.className === "insp-caption-toggle");
    assert.equal(capBox.classList.contains("clamped"), false);
    assert.equal(capText.classList.contains("clamped"), true);
    for (const fn of capToggle.listeners.get("click") || []) fn();
    assert.equal(capText.classList.contains("clamped"), false);
    assert.equal(capToggle.getAttribute("aria-expanded"), "true");

    // 4. handleViewEnterKey() ignores ev.repeat, modifiers, overlays, Home, and opens folder cleanly.
    for (const sel of [
      "#modal-root",
      "#security-modal",
      "#about-modal",
      "#health-modal",
      "#viewer",
      "#context-menu",
      "#context-submenu",
    ]) {
      document.querySelector(sel).hidden = true;
    }
    document.querySelectorAll = () => [];
    const viewEl = document.querySelector("#view");
    state.folders = [
      { id: 1, parent_id: null, name: "Media", sort_order: 0 },
      { id: 2, parent_id: 1, name: "Sub", sort_order: 0 },
    ];
    state.view = { kind: "folder", id: 1, title: "Media" };
    state.source = "folder";
    state.selection.clear();
    state.selectedFolders = new Set([2]);
    assert.equal(
      handleViewEnterKey({ key: "Enter", target: viewEl, repeat: true, preventDefault() {} }),
      false,
    );
    assert.equal(
      handleViewEnterKey({ key: "Enter", target: new FakeElement("button"), preventDefault() {} }),
      false,
    );
    globalThis.fetch = async (url) => {
      if (url.startsWith("/api/v1/folders/2")) {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"folder_id":2,"items":[],"missing":[]}' };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
    };
    let enterPrevented = false;
    assert.equal(
      handleViewEnterKey({
        key: "Enter",
        target: viewEl,
        preventDefault: () => { enterPrevented = true; },
      }),
      true,
    );
    assert.equal(enterPrevented, true);
    assert.equal(state.view.id, 2);

    // 5. syncDetailsHeader toggles role="grid" on .content and onLogout clears it.
    const contentWrap = new FakeElement("div");
    const detailsHead = document.querySelector("#details-head");
    const prevHeadParent = detailsHead.parentElement;
    contentWrap.appendChild(detailsHead);
    try {
      state.viewMode = "details";
      state.view = { kind: "folder", id: 1, title: "Media" };
      syncDetailsHeader({ visible: true });
      assert.equal(contentWrap.getAttribute("role"), "grid");
      assert.equal(contentWrap.getAttribute("aria-label"), "Files");

      document.querySelector = (sel) => (sel === "#auth-bg" ? null : origQuerySelector(sel));
      globalThis.fetch = async (url) => {
        if (url === "/api/v1/auth/status") {
          return { ok: true, status: 200, statusText: "OK", text: async () => '{"state":"logged_out"}' };
        }
        return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
      };
      await onLogout();
      document.querySelector = origQuerySelector;
      assert.equal(contentWrap.hasAttribute("role"), false);
      assert.equal(contentWrap.hasAttribute("aria-label"), false);
    } finally {
      detailsHead.parentElement = prevHeadParent;
    }

    // 6. openSecurityModal() sequence race: latest call ({ tab: "sync" }) wins over slower earlier call;
    //    onSaveSecurity() focuses invalid input on validation error and skips stale #sec-error when locked.
    const tabs = PREF_TABS.map((name) => {
      const b = document.createElement("button");
      b.dataset.prefTab = name;
      return b;
    });
    const panels = PREF_TABS.map((name) => {
      const p = document.createElement("div");
      p.dataset.prefPanel = name;
      return p;
    });
    document.querySelectorAll = (sel) => {
      if (sel === "#security-modal [data-pref-tab]") return tabs;
      if (sel === "#security-modal [data-pref-panel]") return panels;
      return [];
    };
    let releaseFirstSec;
    const firstSecGate = new Promise((r) => { releaseFirstSec = r; });
    let secReqCount = 0;
    globalThis.fetch = async (url) => {
      if (url === "/api/v1/security/status") {
        secReqCount++;
        if (secReqCount === 1) await firstSecGate;
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"passcode_set":false,"lock_timeout_minutes":0}' };
      }
      if (url === "/api/v1/settings/auth-persistence") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"days":30,"last_login_iso":null}' };
      }
      if (url === "/api/v1/settings/storage-limit") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"limit_bytes":0}' };
      }
      if (url === "/api/v1/settings/storage-usage") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"used_bytes":0,"limit_bytes":0,"over":false,"low":false}' };
      }
      if (url === "/api/v1/settings/preferred-player") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"player":"builtin","available":{}}' };
      }
      if (url === "/api/v1/settings/auto-mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false}' };
      }
      if (url === "/api/v1/mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"available":false,"mounted":false,"mountpoint":null}' };
      }
      if (url === "/api/v1/sync/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false,"device_name":"PC","warn_threshold":100}' };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    const slowOpen = openSecurityModal({ tab: "security" });
    const fastOpen = openSecurityModal({ tab: "sync" });
    await fastOpen;
    assert.equal(getActivePreferencesTab(), "sync");
    releaseFirstSec();
    await slowOpen;
    assert.equal(getActivePreferencesTab(), "sync", "stale openSecurityModal must not overwrite newer tab");

    let daysFocused = false;
    let storageFocused = false;
    document.querySelector("#sec-login-days").focus = () => { daysFocused = true; };
    document.querySelector("#sec-storage-limit").focus = () => { storageFocused = true; };
    document.querySelector("#sec-login-days").value = "999";
    await onSaveSecurity();
    assert.equal(daysFocused, true);
    document.querySelector("#sec-login-days").value = "30";
    document.querySelector("#sec-storage-limit").value = "-1";
    await onSaveSecurity();
    assert.equal(storageFocused, true);
    closeSecurityModal();
  } finally {
    closeHealthModal();
    closeSecurityModal();
    clearInspector();
    clearHistory();
    clearContentSelection({ notify: false });
    clearSidebarSelection({ notify: false });
    document.querySelector = origQuerySelector;
    document.querySelectorAll = origQueryAll;
    globalThis.localStorage = origStorage;
    globalThis.fetch = origFetch;
    state.view = prevView;
    state.source = prevSource;
    state.folders = prevFolders;
    state.items = prevItems;
    state.missingItems = prevMissing;
    state.selection = prevSelection;
    state.selectedFolders = prevSelectedFolders;
    state.inspectorOpen = prevInspectorOpen;
    state.viewMode = prevViewMode;
    state.locked = prevLocked;
    applyInspectorLayout();
  }
});

test("Home startup waits for both folders and dialogs before rendering spheres once, and Home refresh swaps without blank flash", async () => {
  const origFetch = globalThis.fetch;
  const origQuerySelector = document.querySelector;
  const origRaf = globalThis.requestAnimationFrame;
  const origCancelRaf = globalThis.cancelAnimationFrame;
  const origRO = globalThis.ResizeObserver;
  const origStorage = globalThis.localStorage;
  const prevView = state.view;
  const prevGraph = state.graph;
  const prevFolders = state.folders;
  const prevDialogs = state.dialogs;
  const prevSaved = state.savedMessages;
  const prevHidden = state.hiddenChannels;
  const prevPasscodeSet = state.passcodeSet;
  const prevLocked = state.locked;
  const prevUnlocked = state.unlocked;
  const prevAutoMount = state.autoMount;

  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  const makeMockCanvas = () => {
    const canvas = new FakeElement("canvas");
    canvas.width = 0;
    canvas.height = 0;
    canvas.getBoundingClientRect = () => ({ left: 0, top: 0, width: 640, height: 400 });
    canvas.getContext = () => ({
      setTransform() {},
      clearRect() {},
      save() {},
      restore() {},
      translate() {},
      scale() {},
      beginPath() {},
      moveTo() {},
      quadraticCurveTo() {},
      stroke() {},
      arc() {},
      fill() {},
      fillRect() {},
      strokeText() {},
      fillText() {},
      createRadialGradient: () => ({ addColorStop() {} }),
    });
    return canvas;
  };

  globalThis.requestAnimationFrame = () => 1;
  globalThis.cancelAnimationFrame = () => {};
  globalThis.ResizeObserver = class {
    observe() {}
    disconnect() {}
  };

  let graphCanvas = makeMockCanvas();
  document.querySelector = (sel) => {
    if (sel === "#graph-canvas") return graphCanvas;
    if (sel === "#auth-bg") return null;
    return origQuerySelector(sel);
  };

  try {
    state.passcodeSet = false;
    state.locked = false;
    state.unlocked = true;
    state.autoMount = false;
    state.view = { kind: "place", id: "home", title: "Home" };
    state.graph = null;
    state.folders = [];
    state.dialogs = [];
    state.savedMessages = null;
    state.hiddenChannels = new Set();

    let releaseDialogs;
    const dialogsGate = new Promise((r) => {
      releaseDialogs = r;
    });
    let statsCalls = 0;
    let releaseSecondStats;
    const secondStatsGate = new Promise((r) => {
      releaseSecondStats = r;
    });

    globalThis.fetch = async (url) => {
      if (url === "/api/v1/auth/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"state":"logged_in"}' };
      }
      if (url === "/api/v1/folders") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify([{ id: 1, parent_id: null, name: "Cinema", color: "#41d3da", sort_order: 0 }]),
        };
      }
      if (url === "/api/v1/chats?refresh=true") {
        await dialogsGate;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify([{ chat_id: -1001, title: "Movies" }]),
        };
      }
      if (url === "/api/v1/chats/saved-messages") {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ chat_id: 777, title: "Saved Messages" }),
        };
      }
      if (url === "/api/v1/folders/stats") {
        statsCalls++;
        if (statsCalls === 2) await secondStatsGate;
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ folders: [{ folder_id: 1, count: 4, bytes: 2048 }] }),
        };
      }
      if (url === "/api/v1/settings/hidden-channels" || url === "/api/v1/settings/channel-order") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"chat_ids":[]}' };
      }
      if (url === "/api/v1/settings/channel-colors") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"colors":{}}' };
      }
      if (url === "/api/v1/settings/preferred-player") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"player":"builtin","available":{}}' };
      }
      if (url === "/api/v1/settings/auto-mount") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false}' };
      }
      if (url === "/api/v1/settings/storage-usage") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"used_bytes":0,"limit_bytes":0,"over":false,"low":false}' };
      }
      if (url === "/api/v1/tags") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"tags":[],"by_item":{}}' };
      }
      if (url === "/api/v1/tags/smart-views") {
        return { ok: true, status: 200, statusText: "OK", text: async () => "[]" };
      }
      if (url === "/api/v1/downloads/transfers") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"items":[],"active_count":0,"mount_uploads_active":0}' };
      }
      if (url === "/api/v1/sync/status") {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"enabled":false,"device_name":"PC","warn_threshold":100}' };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };

    // 1. While loadDialogs(true) is still in flight, fast loadFolders() must NOT render a partial
    //    folders-only Home graph, and the toolbar already displays Home instead of stale Downloads.
    const authPromise = refreshAuth({ deferAutoMount: true });
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(document.querySelector("#view-title").textContent, "Home");
    assert.equal(state.folders.length, 1);
    assert.equal(statsCalls, 0, "must not build Home graph before dialogs finish loading");
    assert.equal(state.graph, null);

    // Once dialogs resolve, Home builds ONCE with all spheres (folder + Saved Messages + channel).
    releaseDialogs();
    assert.equal(await authPromise, true);
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(statsCalls, 1);
    assert.ok(state.graph, "Home graph should be mounted");
    assert.deepEqual(
      state.graph.nodes.map((n) => n.id).sort(),
      ["c-1001", "c777", "f1"],
    );
    assert.equal(document.querySelector("#status-count").textContent, "3 nodes");

    // 2. Refreshing Home while already mounted keeps the previous graph & status intact until
    //    the new stats arrive (preventing a blank flicker frame), then swaps cleanly.
    const firstGraph = state.graph;
    graphCanvas = makeMockCanvas();
    state.dialogs = [
      { chat_id: -1001, title: "Movies" },
      { chat_id: -1002, title: "Music" },
    ];
    refreshHomeIfOpen();
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(state.graph, firstGraph, "previous Home graph must remain mounted during refresh");
    assert.equal(firstGraph._destroyed, false);
    assert.equal(document.querySelector("#view").classList.contains("view-home"), true);
    assert.equal(document.querySelector("#status-count").textContent, "3 nodes");

    releaseSecondStats();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(firstGraph._destroyed, true);
    assert.notEqual(state.graph, firstGraph);
    assert.deepEqual(
      state.graph.nodes.map((n) => n.id).sort(),
      ["c-1001", "c-1002", "c777", "f1"],
    );
    assert.equal(document.querySelector("#status-count").textContent, "4 nodes");
  } finally {
    if (state.graph) {
      state.graph.destroy();
      state.graph = null;
    }
    document.querySelector = origQuerySelector;
    globalThis.fetch = origFetch;
    globalThis.requestAnimationFrame = origRaf;
    globalThis.cancelAnimationFrame = origCancelRaf;
    globalThis.ResizeObserver = origRO;
    globalThis.localStorage = origStorage;
    state.view = prevView;
    state.graph = prevGraph;
    state.folders = prevFolders;
    state.dialogs = prevDialogs;
    state.savedMessages = prevSaved;
    state.hiddenChannels = prevHidden;
    state.passcodeSet = prevPasscodeSet;
    state.locked = prevLocked;
    state.unlocked = prevUnlocked;
    state.autoMount = prevAutoMount;
  }
});

test("fullscreen video Escape exits fullscreen without closing viewer, and closeViewer exits active fullscreen", () => {
  const origFetch = globalThis.fetch;
  const origFsEl = document.fullscreenElement;
  const origExitFs = document.exitFullscreen;
  const viewer = document.querySelector("#viewer");
  const prevViewerHidden = viewer.hidden;
  const calls = [];
  let exits = 0;

  globalThis.fetch = async (url, opts) => {
    calls.push(`${opts?.method || "GET"} ${url}`);
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };

  try {
    viewer.hidden = false;
    document.fullscreenElement = document.createElement("video");
    document.exitFullscreen = () => {
      exits++;
      document.fullscreenElement = null;
      return Promise.resolve();
    };

    // First Escape while in fullscreen exits fullscreen only and keeps the viewer open.
    assert.equal(handleEscapeKey(), true);
    assert.equal(exits, 1);
    assert.equal(viewer.hidden, false);
    assert.equal(calls.includes("POST /api/v1/media/streams/reset"), false);

    // Second Escape (no longer fullscreen) closes the viewer normally.
    assert.equal(handleEscapeKey(), true);
    assert.equal(viewer.hidden, true);

    // Direct closeViewer() (e.g. lock or close button) also exits active fullscreen.
    viewer.hidden = false;
    document.fullscreenElement = document.createElement("video");
    closeViewer({ reset: false });
    assert.equal(exits, 2);
    assert.equal(document.fullscreenElement, null);
    assert.equal(viewer.hidden, true);
  } finally {
    viewer.hidden = prevViewerHidden;
    document.fullscreenElement = origFsEl;
    document.exitFullscreen = origExitFs;
    globalThis.fetch = origFetch;
  }
});

test("updates module notifies portable builds with release link and runs confirmed setup install + graceful quit", async () => {
  const origFetch = globalThis.fetch;
  const origStorage = globalThis.localStorage;
  const origPywebview = window.pywebview;
  const prevLocked = state.locked;
  const prevMount = state.mount;
  const store = new Map();
  globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };

  const toasts = document.querySelector("#toasts");
  const modal = document.querySelector("#update-modal");
  const aboutStatus = document.querySelector("#about-update-status");
  toasts.replaceChildren();
  modal.hidden = true;
  state.locked = false;

  let nextCheckPayload = {
    state: "available",
    current_version: "1.0.0",
    install_kind: "windows_portable",
    can_auto_update: false,
    can_auto_update_reason: "Portable build — download the new release from GitHub.",
    update_available: true,
    latest_version: "1.2.0",
    release_url: "https://github.com/marcotag93/Corbula/releases/tag/v1.2.0",
    release_notes: "Portable notes",
    asset_name: "Corbula-1.2.0-windows-x64-portable.exe",
    asset_size: 40 * 1024 * 1024,
    has_checksum: true,
    downloaded_bytes: 0,
    total_bytes: 0,
    error: null,
  };
  let installPayload = null;
  let quitCalls = 0;
  const calls = [];
  window.pywebview = { api: { quit: () => { quitCalls++; } } };

  globalThis.fetch = async (url, opts) => {
    const method = opts?.method || "GET";
    calls.push(`${method} ${url}`);
    if (url.endsWith("/updates/check")) {
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(nextCheckPayload) };
    }
    if (url.endsWith("/updates/install")) {
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(installPayload) };
    }
    if (url.endsWith("/updates/open-release")) {
      return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify({ opened: true, url: nextCheckPayload.release_url }) };
    }
    return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
  };

  const collectButtons = (node) => {
    const out = [];
    for (const child of node?.children || []) {
      if (child.tagName === "BUTTON") out.push(child);
      out.push(...collectButtons(child));
    }
    return out;
  };

  try {
    // 1. Portable build shows squared toast with Open Release only (no Update… button).
    await checkForUpdates({ manual: false, force: false });
    assert.equal(toasts.children.length, 1);
    const toastEl = toasts.children[0];
    const buttons = collectButtons(toastEl);
    assert.ok(buttons.some((b) => b.textContent === "Open Release"));
    assert.ok(!buttons.some((b) => b.textContent === "Update…"));
    assert.match(aboutStatus.textContent, /1\.2\.0/);

    // Clicking Open Release triggers POST /api/v1/updates/open-release.
    buttons.find((b) => b.textContent === "Open Release").listeners.get("click")[0]({});
    await new Promise((r) => setTimeout(r, 5));
    assert.ok(calls.includes("POST /api/v1/updates/open-release"));

    // Dismissing stores the dismissed version so automatic startup checks stay quiet.
    buttons.find((b) => b.className === "toast-close").listeners.get("click")[0]({});
    assert.equal(store.get(DISMISSED_UPDATE_KEY), "1.2.0");
    assert.equal(toasts.children.length, 0);
    await checkForUpdates({ manual: false, force: false });
    assert.equal(toasts.children.length, 0);

    // 2. Windows Setup build shows Update… button, opens confirmation modal with mount warning,
    //    and triggers graceful pywebview quit once verified and ready_to_restart.
    store.clear();
    state.mount = { mounted: true, mountpoint: "Y:" };
    nextCheckPayload = {
      ...nextCheckPayload,
      install_kind: "windows_setup",
      can_auto_update: true,
      can_auto_update_reason: "Installed via Windows Setup — supports in-app updates.",
      asset_name: "Corbula-1.2.0-windows-x64-setup.exe",
    };
    installPayload = {
      ...nextCheckPayload,
      state: "ready_to_restart",
      downloaded_bytes: nextCheckPayload.asset_size,
      total_bytes: nextCheckPayload.asset_size,
    };

    assert.match(
      formatUpdateProgress({ state: "downloading", downloaded_bytes: 512, total_bytes: 1024 }),
      /50%/,
    );
    await checkForUpdates({ manual: false, force: false });
    assert.equal(toasts.children.length, 1);
    const setupBtns = collectButtons(toasts.children[0]);
    assert.ok(setupBtns.some((b) => b.textContent === "Update…"));

    openUpdateModal(nextCheckPayload);
    assert.equal(modal.hidden, false);
    assert.match(document.querySelector("#update-versions").textContent, /1\.0\.0.*1\.2\.0/);
    assert.match(document.querySelector("#update-warning").textContent, /unmounted/i);

    await confirmAndInstallUpdate();
    await new Promise((r) => setTimeout(r, 180));
    assert.ok(calls.includes("POST /api/v1/updates/install"));
    assert.equal(quitCalls, 1);

    resetUpdateUi({ clearStatus: true });
    assert.equal(modal.hidden, true);
    assert.equal(toasts.children.length, 0);

    // 3. Double-click guard, live mount-upload block, cancel-during-install, and restart-timer cancel on lock.
    calls.length = 0;
    quitCalls = 0;
    let liveMountUploads = 1;
    let releaseInstall;
    const installGate = new Promise((r) => {
      releaseInstall = r;
    });
    globalThis.fetch = async (url, opts) => {
      const method = opts?.method || "GET";
      calls.push(`${method} ${url}`);
      if (url.endsWith("/downloads/transfers")) {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () =>
            JSON.stringify({
              items: [],
              active_count: liveMountUploads,
              mount_uploads_active: liveMountUploads,
            }),
        };
      }
      if (url.endsWith("/updates/install")) {
        await installGate;
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(installPayload) };
      }
      if (url.endsWith("/updates/cancel")) {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ ...nextCheckPayload, state: "available" }),
        };
      }
      if (url.endsWith("/updates/open-release")) {
        return {
          ok: true,
          status: 200,
          statusText: "OK",
          text: async () => JSON.stringify({ opened: false, url: nextCheckPayload.release_url }),
        };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };

    openUpdateModal(nextCheckPayload);
    // Live mount upload discovered from /downloads/transfers blocks install before POST /install.
    assert.equal(await confirmAndInstallUpdate(), null);
    assert.equal(calls.filter((c) => c === "POST /api/v1/updates/install").length, 0);

    // Once mount uploads clear, concurrent double-clicks send only ONE POST /updates/install,
    // and dismissing the modal while in flight prevents a stale ready_to_restart quit.
    liveMountUploads = 0;
    const first = confirmAndInstallUpdate();
    const second = confirmAndInstallUpdate();
    await new Promise((r) => setTimeout(r, 15));
    assert.equal(calls.filter((c) => c === "POST /api/v1/updates/install").length, 1);
    closeUpdateModal({ cancelActive: true });
    releaseInstall();
    await Promise.all([first, second]);
    await new Promise((r) => setTimeout(r, 180));
    assert.equal(quitCalls, 0);

    // Resetting UI (lock/logout) during the 150ms graceful restart delay must cancel pywebview.api.quit().
    globalThis.fetch = async (url) => {
      if (url.endsWith("/downloads/transfers")) {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"items":[],"active_count":0,"mount_uploads_active":0}' };
      }
      if (url.endsWith("/updates/install")) {
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(installPayload) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    openUpdateModal(nextCheckPayload);
    await confirmAndInstallUpdate();
    resetUpdateUi();
    await new Promise((r) => setTimeout(r, 180));
    assert.equal(quitCalls, 0);

    // Reopening modal while downloading resumes polling and survives a transient poll error.
    let statusPolls = 0;
    globalThis.fetch = async (url) => {
      if (url.endsWith("/downloads/transfers")) {
        return { ok: true, status: 200, statusText: "OK", text: async () => '{"items":[],"active_count":0,"mount_uploads_active":0}' };
      }
      if (url.endsWith("/updates/status")) {
        statusPolls++;
        if (statusPolls === 1) throw new Error("transient glitch");
        return { ok: true, status: 200, statusText: "OK", text: async () => JSON.stringify(installPayload) };
      }
      return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
    };
    openUpdateModal({ ...nextCheckPayload, state: "downloading", downloaded_bytes: 10, total_bytes: 100 });
    await new Promise((r) => setTimeout(r, 950));
    assert.ok(statusPolls >= 2, "polling must retry after transient error");
    assert.equal(quitCalls, 1);
  } finally {
    resetUpdateUi({ clearStatus: true });
    globalThis.fetch = origFetch;
    globalThis.localStorage = origStorage;
    window.pywebview = origPywebview;
    state.locked = prevLocked;
    state.mount = prevMount;
  }
});
