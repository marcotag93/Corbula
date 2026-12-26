// Thin REST client for the local FastAPI backend.
const BASE = "/api/v1";
const CSRF_TOKEN =
  typeof document !== "undefined"
    ? document.querySelector('meta[name="corbula-token"]')?.getAttribute("content") || ""
    : "";

export function csrfHeaders(method, token = CSRF_TOKEN) {
  const upper = (method || "GET").toUpperCase();
  if (upper === "GET" || upper === "HEAD" || upper === "OPTIONS" || !token) {
    return {};
  }
  return { "X-Corbula-Token": token };
}

export function parseJsonSafe(text) {
  if (!text) return { ok: true, data: null };
  try {
    return { ok: true, data: JSON.parse(text) };
  } catch {
    return { ok: false, data: null };
  }
}

export function formatApiError(data, rawText, statusText) {
  if (data && typeof data === "object" && data.detail != null) {
    if (typeof data.detail === "string") return data.detail;
    if (Array.isArray(data.detail)) {
      const parts = data.detail
        .map((item) => {
          if (typeof item === "string") return item;
          if (item && typeof item === "object") {
            const msg = item.msg || item.message || JSON.stringify(item);
            const loc = Array.isArray(item.loc)
              ? item.loc.filter((p) => p !== "body" && p !== "query" && p !== "path").join(".")
              : "";
            return loc ? `${loc}: ${msg}` : String(msg);
          }
          return String(item);
        })
        .filter(Boolean);
      if (parts.length) return parts.join("; ");
    } else if (typeof data.detail === "object") {
      return JSON.stringify(data.detail);
    } else {
      return String(data.detail);
    }
  }
  if (rawText && rawText.trim()) return rawText.trim();
  return statusText || "Request failed";
}

// A 423 means the server gate considers the session locked while the client
// thought otherwise (e.g. the backend restarted). Fail closed: signal the app
// to show the lock screen so the user re-authenticates.
function onLocked() {
  if (typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("corbula:locked"));
  }
}

async function request(path, options = {}) {
  const headers = {
    "Content-Type": "application/json",
    ...csrfHeaders(options.method),
    ...(options.headers || {}),
  };
  const res = await fetch(BASE + path, {
    ...options,
    headers,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  if (res.status === 423) onLocked();
  if (res.status === 204) return null;
  const text = await res.text();
  const parsed = parseJsonSafe(text);
  if (!res.ok) {
    const err = new Error(formatApiError(parsed.data, text, res.statusText));
    err.status = res.status;
    throw err;
  }
  return parsed.ok ? parsed.data : null;
}

async function uploadFile(path, file, signal) {
  const form = new FormData();
  form.append("file", file, file.name);
  const res = await fetch(BASE + path, {
    method: "POST",
    headers: csrfHeaders("POST"),
    body: form,
    signal,
  });
  if (res.status === 423) onLocked();
  const text = await res.text();
  const parsed = parseJsonSafe(text);
  if (!res.ok) {
    const err = new Error(formatApiError(parsed.data, text, res.statusText));
    err.status = res.status;
    throw err;
  }
  return parsed.ok ? parsed.data : null;
}

export const api = {
  meta: () => request("/meta"),
  auth: {
    status: () => request("/auth/status"),
    setCredentials: (api_id, api_hash) =>
      request("/auth/credentials", { method: "POST", body: { api_id, api_hash } }),
    start: (phone) => request("/auth/start", { method: "POST", body: { phone } }),
    code: (code) => request("/auth/code", { method: "POST", body: { code } }),
    password: (password) =>
      request("/auth/password", { method: "POST", body: { password } }),
    logout: () => request("/auth/logout", { method: "POST" }),
  },
  chats: {
    list: (refresh = false) => request(`/chats${refresh ? "?refresh=true" : ""}`),
    savedMessages: () => request("/chats/saved-messages"),
    messages: (chatId, { offsetId = 0, limit = 50, mediaOnly = true, search = "" } = {}) =>
      request(
        `/chats/${chatId}/messages?offset_id=${offsetId}&limit=${limit}&media_only=${mediaOnly}` +
          (search ? `&search=${encodeURIComponent(search)}` : ""),
      ),
  },
  folders: {
    list: () => request("/folders"),
    revision: () => request("/folders/revision"),
    stats: () => request("/folders/stats"),
    create: (name, parent_id = null) =>
      request("/folders", { method: "POST", body: { name, parent_id } }),
    rename: (id, name) =>
      request(`/folders/${id}`, { method: "PATCH", body: { name } }),
    delete: (id) => request(`/folders/${id}`, { method: "DELETE" }),
    setColor: (id, color) =>
      request(`/folders/${id}/color`, { method: "PUT", body: { color } }),
    clearContents: (id) => request(`/folders/${id}/items`, { method: "DELETE" }),
    snapshot: (id) => request(`/folders/${id}/snapshot`),
    restore: (snapshot) =>
      request("/folders/restore", { method: "POST", body: snapshot }),
    export: () => request("/folders/export"),
    exportFolder: (id) => request(`/folders/${id}/export`),
    import: (data) => request("/folders/import", { method: "POST", body: data }),
    contents: (id, refresh = false) =>
      request(`/folders/${id}${refresh ? "?refresh=true" : ""}`),
    search: (q = "", { kind = "", minSize = null, maxSize = null, tags = [], limit = 200 } = {}) => {
      const params = new URLSearchParams();
      if (q) params.set("q", q);
      const kinds = Array.isArray(kind) ? kind : (kind ? [kind] : []);
      for (const k of kinds) {
        if (k) params.append("kind", k);
      }
      if (minSize != null && Number.isFinite(minSize) && minSize >= 0) {
        params.set("min_size", String(Math.floor(minSize)));
      }
      if (maxSize != null && Number.isFinite(maxSize) && maxSize >= 0) {
        params.set("max_size", String(Math.floor(maxSize)));
      }
      const tagList = Array.isArray(tags) ? tags : (tags ? [tags] : []);
      for (const t of tagList) {
        if (t) params.append("tag", t);
      }
      params.set("limit", String(limit));
      return request(`/folders/search?${params.toString()}`);
    },
    addItem: (id, chat_id, message_id) =>
      request(`/folders/${id}/items`, {
        method: "POST",
        body: { chat_id, message_id },
      }),
    removeItem: (id, itemId) =>
      request(`/folders/${id}/items/${itemId}`, { method: "DELETE" }),
    removeMessage: (id, chatId, messageId) =>
      request(`/folders/${id}/messages/${chatId}/${messageId}`, {
        method: "DELETE",
      }),
    bulkLink: (folder_id, items) =>
      request("/folders/items/bulk-link", {
        method: "POST",
        body: { folder_id, items },
      }),
    bulkUnlink: (folder_id, items) =>
      request("/folders/items/bulk-unlink", {
        method: "POST",
        body: { folder_id, items },
      }),
    bulkMove: (source_folder_id, target_folder_id, items) =>
      request("/folders/items/bulk-move", {
        method: "POST",
        body: { source_folder_id, target_folder_id, items },
      }),
    move: (id, parent_id, sort_order = 0) =>
      request(`/folders/${id}/move`, {
        method: "PATCH",
        body: { parent_id, sort_order },
      }),
    reorder: (parent_id, ordered_ids) =>
      request("/folders/reorder", {
        method: "PUT",
        body: { parent_id, ordered_ids },
      }),
    setUploadChannel: (id, chat_id) =>
      request(`/folders/${id}/upload-channel`, {
        method: "PUT",
        body: { chat_id },
      }),
    upload: (id, file, signal, progressToken) =>
      uploadFile(
        `/folders/${id}/upload${progressToken ? `?progress_token=${progressToken}` : ""}`,
        file,
        signal,
      ),
    uploadPath: (id, token, signal, progressToken) =>
      request(
        `/folders/${id}/upload-path${progressToken ? `?progress_token=${progressToken}` : ""}`,
        { method: "POST", body: { token }, signal },
      ),
    uploadProgress: (token) =>
      request(`/folders/upload-progress/${encodeURIComponent(token)}`),
  },
  tags: {
    list: () => request("/tags"),
    add: (items, tags) => request("/tags/add", { method: "POST", body: { items, tags } }),
    remove: (items, tags) => request("/tags/remove", { method: "POST", body: { items, tags } }),
    listSmartViews: () => request("/tags/smart-views"),
    createSmartView: (body) => request("/tags/smart-views", { method: "POST", body }),
    updateSmartView: (id, body) => request(`/tags/smart-views/${id}`, { method: "PATCH", body }),
    deleteSmartView: (id) => request(`/tags/smart-views/${id}`, { method: "DELETE" }),
  },
  downloads: {
    list: () => request("/downloads"),
    start: (chat_id, message_id, file_name) =>
      request("/downloads", {
        method: "POST",
        body: { chat_id, message_id, file_name },
      }),
    files: () => request("/downloads/files"),
    openLocal: (name) =>
      request("/downloads/files/open", { method: "POST", body: { name } }),
    revealLocal: (name) =>
      request("/downloads/files/reveal", { method: "POST", body: { name } }),
    get: (id) => request(`/downloads/${id}`),
    cancel: (id) => request(`/downloads/${id}/cancel`, { method: "POST" }),
    remove: (id) => request(`/downloads/${id}`, { method: "DELETE" }),
    reveal: (id) => request(`/downloads/${id}/reveal`, { method: "POST" }),
    open: (id) => request(`/downloads/${id}/open`, { method: "POST" }),
  },
  transfers: {
    list: () => request("/downloads/transfers"),
    clearFinished: () => request("/downloads/transfers/finished", { method: "DELETE" }),
    cancelUpload: (id) =>
      request(`/downloads/uploads/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
    removeUpload: (id) =>
      request(`/downloads/uploads/${encodeURIComponent(id)}`, { method: "DELETE" }),
  },
  settings: {
    getDownloadsPath: () => request("/settings/downloads-path"),
    setDownloadsPath: (path) =>
      request("/settings/downloads-path", { method: "PUT", body: { path } }),
    getAuthPersistence: () => request("/settings/auth-persistence"),
    setAuthPersistence: (days) =>
      request("/settings/auth-persistence", { method: "PUT", body: { days } }),
    getStorageLimit: () => request("/settings/storage-limit"),
    setStorageLimit: (limit_bytes) =>
      request("/settings/storage-limit", {
        method: "PUT",
        body: { limit_bytes },
      }),
    getStorageUsage: () => request("/settings/storage-usage"),
    getPreferredPlayer: () => request("/settings/preferred-player"),
    setPreferredPlayer: (player) =>
      request("/settings/preferred-player", { method: "PUT", body: { player } }),
    getAutoMount: () => request("/settings/auto-mount"),
    setAutoMount: (enabled) =>
      request("/settings/auto-mount", { method: "PUT", body: { enabled } }),
    getSystemHealth: () => request("/settings/system-health"),
    getHiddenChannels: () => request("/settings/hidden-channels"),
    hideChannel: (chat_id) =>
      request("/settings/hidden-channels", { method: "POST", body: { chat_id } }),
    unhideChannel: (chatId) =>
      request(`/settings/hidden-channels/${chatId}`, { method: "DELETE" }),
    showAllChannels: () =>
      request("/settings/hidden-channels", { method: "DELETE" }),
    getChannelOrder: () => request("/settings/channel-order"),
    setChannelOrder: (chat_ids) =>
      request("/settings/channel-order", {
        method: "PUT",
        body: { chat_ids },
      }),
    getChannelColors: () => request("/settings/channel-colors"),
    setChannelColor: (chat_id, color) =>
      request("/settings/channel-colors", {
        method: "PUT",
        body: { chat_id, color },
      }),
  },
  mount: {
    status: () => request("/mount"),
    notices: () => request("/mount/notices"),
    activity: () => request("/mount/activity"),
    mount: (drive) => request("/mount", { method: "POST", body: { drive } }),
    unmount: () => request("/mount", { method: "DELETE" }),
  },
  sync: {
    status: () => request("/sync/status"),
    autoCreateChannel: () => request("/sync/channel/auto-create", { method: "POST" }),
    setSettings: (body) => request("/sync/settings", { method: "PUT", body }),
    pull: () => request("/sync/pull", { method: "POST" }),
    push: () => request("/sync/push", { method: "POST" }),
    segmentCount: () => request("/sync/segment-count"),
    enableEncryption: (passphrase, push_snapshot = true) =>
      request("/sync/encryption", { method: "PUT", body: { passphrase, push_snapshot } }),
    disableEncryption: () => request("/sync/encryption", { method: "DELETE" }),
    resetEpoch: () => request("/sync/reset-epoch", { method: "POST" }),
    prunePlan: () => request("/sync/prune-plan", { method: "POST" }),
  },
  security: {
    status: () => request("/security/status"),
    setPasscode: (passcode, current = null) =>
      request("/security/passcode", { method: "POST", body: { passcode, current } }),
    verifyPasscode: (passcode) =>
      request("/security/passcode/verify", { method: "POST", body: { passcode } }),
    lock: () => request("/security/lock", { method: "POST" }),
    disablePasscode: (current) =>
      request("/security/passcode/disable", { method: "POST", body: { current } }),
    reset: () => request("/security/reset", { method: "POST" }),
    setLockTimeout: (minutes) =>
      request("/security/lock-timeout", { method: "PUT", body: { minutes } }),
  },
  updates: {
    status: () => request("/updates/status"),
    check: (force = false) =>
      request("/updates/check", { method: "POST", body: { force: !!force } }),
    install: () => request("/updates/install", { method: "POST" }),
    cancel: () => request("/updates/cancel", { method: "POST" }),
    openRelease: () => request("/updates/open-release", { method: "POST" }),
  },
  thumbUrl: (chatId, messageId) => `${BASE}/thumbs/${chatId}/${messageId}`,
  mediaUrl: (chatId, messageId) => `${BASE}/media/${chatId}/${messageId}`,
  mediaTranscodeUrl: (chatId, messageId, hevcOk = false, audio = null, seek = 0) => {
    const params = new URLSearchParams();
    if (hevcOk) params.set("hevc_ok", "1");
    if (audio != null) params.set("audio", String(audio));
    if (seek > 0) params.set("seek", seek.toFixed(2));
    const query = params.toString();
    return `${BASE}/media/${chatId}/${messageId}/transcode${query ? `?${query}` : ""}`;
  },
  mediaTracks: (chatId, messageId) => request(`/media/${chatId}/${messageId}/tracks`),
  subtitleUrl: (chatId, messageId, index, seek = 0, dur = null, window = null) => {
    const params = new URLSearchParams();
    if (seek > 0) params.set("seek", seek.toFixed(2));
    if (dur != null) params.set("dur", String(dur));
    if (window != null) params.set("window", String(window));
    const query = params.toString();
    return `${BASE}/media/${chatId}/${messageId}/subtitle/${index}${query ? `?${query}` : ""}`;
  },
  externalPlayers: () => request("/media/external-players"),
  openInExternalPlayer: (chatId, messageId, player) =>
    request(`/media/${chatId}/${messageId}/external-player`, {
      method: "POST",
      body: { player },
    }),
  openInVlc: (chatId, messageId) =>
    request(`/media/${chatId}/${messageId}/vlc`, { method: "POST" }),
  resetStreams: () => request("/media/streams/reset", { method: "POST" }),
  streamsActive: () => request("/media/streams/active"),
};
