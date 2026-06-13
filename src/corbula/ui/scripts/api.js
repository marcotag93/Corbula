// Thin REST client for the local FastAPI backend.
const BASE = "/api/v1";

// A 423 means the server gate considers the session locked while the client
// thought otherwise (e.g. the backend restarted). Fail closed: signal the app
// to show the lock screen so the user re-authenticates.
function onLocked() {
  window.dispatchEvent(new CustomEvent("corbula:locked"));
}

async function request(path, options = {}) {
  const res = await fetch(BASE + path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  if (res.status === 423) onLocked();
  if (res.status === 204) return null;
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = (data && data.detail) || res.statusText;
    throw new Error(detail);
  }
  return data;
}

async function uploadFile(path, file, signal) {
  const form = new FormData();
  form.append("file", file, file.name);
  const res = await fetch(BASE + path, { method: "POST", body: form, signal });
  if (res.status === 423) onLocked();
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    throw new Error((data && data.detail) || res.statusText);
  }
  return data;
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
    contents: (id) => request(`/folders/${id}`),
    search: (q, { limit = 200 } = {}) =>
      request(`/folders/search?q=${encodeURIComponent(q)}&limit=${limit}`),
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
    uploadPath: (id, path, signal, progressToken) =>
      request(
        `/folders/${id}/upload-path${progressToken ? `?progress_token=${progressToken}` : ""}`,
        { method: "POST", body: { path }, signal },
      ),
    uploadProgress: (token) =>
      request(`/folders/upload-progress/${encodeURIComponent(token)}`),
  },
  downloads: {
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
    reveal: (id) => request(`/downloads/${id}/reveal`, { method: "POST" }),
    open: (id) => request(`/downloads/${id}/open`, { method: "POST" }),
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
    getTheme: () => request("/settings/theme"),
    setTheme: (theme) =>
      request("/settings/theme", { method: "PUT", body: { theme } }),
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
    setSettings: (body) => request("/sync/settings", { method: "PUT", body }),
    pull: () => request("/sync/pull", { method: "POST" }),
    push: () => request("/sync/push", { method: "POST" }),
    segmentCount: () => request("/sync/segment-count"),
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
  openInVlc: (chatId, messageId) =>
    request(`/media/${chatId}/${messageId}/vlc`, { method: "POST" }),
  resetStreams: () => request("/media/streams/reset", { method: "POST" }),
  streamsActive: () => request("/media/streams/active"),
};
