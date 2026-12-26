import assert from "node:assert/strict";
import test from "node:test";
import { installMinimalDom, registerUiLoader } from "./_register.mjs";

registerUiLoader();
const { dispatched } = installMinimalDom();
const { api, csrfHeaders, formatApiError, parseJsonSafe } = await import("/scripts/api.js");

test("parseJsonSafe handles valid JSON, empty string, and plain text without throwing", () => {
  assert.deepEqual(parseJsonSafe('{"ok":true}'), { ok: true, data: { ok: true } });
  assert.deepEqual(parseJsonSafe(""), { ok: true, data: null });
  assert.deepEqual(parseJsonSafe("Request body too large"), { ok: false, data: null });
});

test("formatApiError formats string detail, Pydantic 422 arrays, and plain text bodies", () => {
  assert.equal(formatApiError({ detail: "Folder not found" }, "", "Not Found"), "Folder not found");
  assert.equal(
    formatApiError(
      {
        detail: [
          { loc: ["body", "name"], msg: "String should have at least 1 character" },
          { loc: ["body", "color"], msg: "String should match pattern" },
        ],
      },
      "",
      "Unprocessable Entity",
    ),
    "name: String should have at least 1 character; color: String should match pattern",
  );
  assert.equal(
    formatApiError(null, "Request body too large", "Payload Too Large"),
    "Request body too large",
  );
  assert.equal(formatApiError(null, "   ", "Bad Gateway"), "Bad Gateway");
});

test("csrfHeaders attaches X-Corbula-Token only on state-changing methods", () => {
  assert.deepEqual(csrfHeaders("GET", "abc"), {});
  assert.deepEqual(csrfHeaders("HEAD", "abc"), {});
  assert.deepEqual(csrfHeaders("OPTIONS", "abc"), {});
  assert.deepEqual(csrfHeaders("POST", "abc"), { "X-Corbula-Token": "abc" });
  assert.deepEqual(csrfHeaders("DELETE", "abc"), { "X-Corbula-Token": "abc" });
  assert.deepEqual(csrfHeaders("POST", ""), {});
});

test("api requests attach HTTP status, tolerate plain-text 413, and dispatch 423 lock", async () => {
  const originalFetch = globalThis.fetch;
  try {
    globalThis.fetch = async () => ({
      ok: false,
      status: 413,
      statusText: "Payload Too Large",
      text: async () => "Request body too large",
    });
    await assert.rejects(
      () => api.folders.create("Movies"),
      (err) => err.status === 413 && err.message === "Request body too large",
    );

    globalThis.fetch = async () => ({
      ok: false,
      status: 422,
      statusText: "Unprocessable Entity",
      text: async () =>
        JSON.stringify({ detail: [{ loc: ["body", "name"], msg: "Field required" }] }),
    });
    await assert.rejects(
      () => api.folders.create(""),
      (err) => err.status === 422 && err.message === "name: Field required",
    );

    dispatched.length = 0;
    globalThis.fetch = async () => ({
      ok: false,
      status: 423,
      statusText: "Locked",
      text: async () => JSON.stringify({ detail: "App is locked" }),
    });
    await assert.rejects(
      () => api.folders.list(),
      (err) => err.status === 423 && err.message === "App is locked",
    );
    assert.equal(dispatched.length, 1);
    assert.equal(dispatched[0].type, "corbula:locked");

    globalThis.fetch = async () => ({
      ok: true,
      status: 204,
      statusText: "No Content",
      text: async () => "",
    });
    assert.equal(await api.folders.delete(1), null);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.folders.search encodes empty queries, kind facets, and byte size bounds", async () => {
  const originalFetch = globalThis.fetch;
  const urls = [];
  globalThis.fetch = async (url) => {
    urls.push(url);
    return { ok: true, status: 200, statusText: "OK", text: async () => '{"items":[]}' };
  };
  try {
    await api.folders.search("", { kind: "video", minSize: 524288000, maxSize: 1048576000 });
    await api.folders.search("lecture", { kind: ["video", "audio"], minSize: 0, limit: 50 });
    await api.folders.search("clip", { minSize: Number.NaN, maxSize: -10 });

    assert.deepEqual(urls, [
      "/api/v1/folders/search?kind=video&min_size=524288000&max_size=1048576000&limit=200",
      "/api/v1/folders/search?q=lecture&kind=video&kind=audio&min_size=0&limit=50",
      "/api/v1/folders/search?q=clip&limit=200",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.downloads and api.transfers hit expected transfer queue routes", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push(`${opts?.method || "GET"} ${url}`);
    return { ok: true, status: 204, statusText: "No Content", text: async () => "" };
  };
  try {
    await api.downloads.list();
    await api.downloads.remove("dl-1");
    await api.transfers.list();
    await api.transfers.clearFinished();
    await api.transfers.cancelUpload("up-1");
    await api.transfers.removeUpload("up-1");
    assert.deepEqual(calls, [
      "GET /api/v1/downloads",
      "DELETE /api/v1/downloads/dl-1",
      "GET /api/v1/downloads/transfers",
      "DELETE /api/v1/downloads/transfers/finished",
      "POST /api/v1/downloads/uploads/up-1/cancel",
      "DELETE /api/v1/downloads/uploads/up-1",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.sync encryption, epoch reset, prune-plan, auto-create, and Auto-GC settings", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push({
      req: `${opts?.method || "GET"} ${url}`,
      body: opts?.body ? JSON.parse(opts.body) : null,
    });
    return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
  };
  try {
    await api.sync.enableEncryption("strong-passphrase", true);
    await api.sync.disableEncryption();
    await api.sync.resetEpoch();
    await api.sync.prunePlan();
    await api.sync.autoCreateChannel();
    await api.sync.setSettings({
      enabled: true,
      device_name: "Workstation",
      auto_gc: true,
      auto_create_channel: true,
    });
    assert.deepEqual(
      calls.map((c) => c.req),
      [
        "PUT /api/v1/sync/encryption",
        "DELETE /api/v1/sync/encryption",
        "POST /api/v1/sync/reset-epoch",
        "POST /api/v1/sync/prune-plan",
        "POST /api/v1/sync/channel/auto-create",
        "PUT /api/v1/sync/settings",
      ],
    );
    assert.deepEqual(calls.at(-1).body, {
      enabled: true,
      device_name: "Workstation",
      auto_gc: true,
      auto_create_channel: true,
    });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.folders bulk endpoints, tag search param, and api.tags endpoints", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push(`${opts?.method || "GET"} ${url}`);
    return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
  };
  try {
    await api.folders.bulkLink(1, [{ chat_id: 10, message_id: 1 }]);
    await api.folders.bulkUnlink(1, [{ chat_id: 10, message_id: 1 }]);
    await api.folders.bulkMove(1, 2, [{ chat_id: 10, message_id: 1 }]);
    await api.folders.search("", { tags: ["4k", "fav"] });
    await api.tags.list();
    await api.tags.add([{ chat_id: 10, message_id: 1 }], ["4k"]);
    await api.tags.remove([{ chat_id: 10, message_id: 1 }], ["4k"]);
    await api.tags.listSmartViews();
    await api.tags.createSmartView({ name: "Big" });
    await api.tags.updateSmartView(7, { name: "Bigger" });
    await api.tags.deleteSmartView(7);
    assert.deepEqual(calls, [
      "POST /api/v1/folders/items/bulk-link",
      "POST /api/v1/folders/items/bulk-unlink",
      "POST /api/v1/folders/items/bulk-move",
      "GET /api/v1/folders/search?tag=4k&tag=fav&limit=200",
      "GET /api/v1/tags",
      "POST /api/v1/tags/add",
      "POST /api/v1/tags/remove",
      "GET /api/v1/tags/smart-views",
      "POST /api/v1/tags/smart-views",
      "PATCH /api/v1/tags/smart-views/7",
      "DELETE /api/v1/tags/smart-views/7",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.settings auto-mount and system-health endpoints", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push(`${opts?.method || "GET"} ${url}`);
    return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
  };
  try {
    await api.settings.getAutoMount();
    await api.settings.setAutoMount(true);
    await api.settings.getSystemHealth();
    assert.deepEqual(calls, [
      "GET /api/v1/settings/auto-mount",
      "PUT /api/v1/settings/auto-mount",
      "GET /api/v1/settings/system-health",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("api.updates hits expected release check, install, cancel, and open-release routes", async () => {
  const originalFetch = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async (url, opts) => {
    calls.push(`${opts?.method || "GET"} ${url}`);
    return { ok: true, status: 200, statusText: "OK", text: async () => "{}" };
  };
  try {
    await api.updates.status();
    await api.updates.check(true);
    await api.updates.install();
    await api.updates.cancel();
    await api.updates.openRelease();
    assert.deepEqual(calls, [
      "GET /api/v1/updates/status",
      "POST /api/v1/updates/check",
      "POST /api/v1/updates/install",
      "POST /api/v1/updates/cancel",
      "POST /api/v1/updates/open-release",
    ]);
  } finally {
    globalThis.fetch = originalFetch;
  }
});
