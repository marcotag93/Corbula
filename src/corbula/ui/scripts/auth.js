import { api } from "/scripts/api.js";
import { CorbulaGraph } from "/scripts/graph.js";
import { $, state, COLOR_SWATCHES } from "/scripts/core.js";
import { lockApp, maybeWarnStorage, updateLockControls } from "/scripts/security.js";
import { loadFolders, loadDialogs } from "/scripts/sidebar.js";
import { renderPathbar, closeAllPopovers } from "/scripts/navigation.js";
import { renderView } from "/scripts/content.js";
import { clearHistory } from "/scripts/history.js";
import { initSync, maybeWarnSyncSegments } from "/scripts/sync.js";

export function showShell(name) {
  $("#auth-shell").hidden = name !== "auth";
  $("#app-shell").hidden = name !== "app";
  $("#lock-shell").hidden = name !== "lock";
  if (name === "auth") startAuthBackdrop();
  else stopAuthBackdrop();
}

/* -------- Login constellation backdrop -------- */
let authBackdrop = null;

// A decorative, non-interactive constellation behind the login card — the same
// engine as the Home graph, fed throwaway data and pinned to ignore the cursor.
function startAuthBackdrop() {
  if (authBackdrop) return;
  const canvas = $("#auth-bg");
  if (!canvas) return;
  authBackdrop = new CorbulaGraph(canvas, { data: decorativeGraphData() });
}

function stopAuthBackdrop() {
  if (authBackdrop) {
    authBackdrop.destroy();
    authBackdrop = null;
  }
}

function decorativeGraphData() {
  const nodes = [];
  const links = [];
  const count = 14;
  for (let i = 0; i < count; i++) {
    nodes.push({
      id: `d${i}`,
      label: "",
      type: "channel",
      color: COLOR_SWATCHES[i % COLOR_SWATCHES.length],
      bytes: 1 + Math.floor(Math.random() * 80) ** 2,
    });
    if (i > 0 && Math.random() < 0.7) {
      links.push({ source: `d${Math.floor(Math.random() * i)}`, target: `d${i}`, kind: "nest" });
    }
  }
  return { nodes, links };
}

/* -------- Auth -------- */
export async function refreshAuth() {
  let st;
  try {
    st = await api.auth.status();
  } catch {
    st = { state: "logged_out" };
  }
  // The passcode guards only a signed-in session. If we are not signed in, wipe
  // any leftover passcode (e.g. one that survived a logout under an older build,
  // or a session that expired) so it can't lock a subsequent login.
  if (st.state !== "logged_in" && state.passcodeSet) {
    try {
      await api.security.reset();
    } catch {
      /* ignore — best-effort cleanup */
    }
    state.passcodeSet = false;
    state.locked = false;
    state.unlocked = false;
    state.lockTimeoutMinutes = 0;
    updateLockControls();
  }
  switch (st.state) {
    case "logged_in":
      // Gate a signed-in session behind the passcode until it is unlocked.
      if (state.passcodeSet && !state.unlocked) {
        lockApp();
        return;
      }
      showShell("app");
      await Promise.all([loadFolders(), loadDialogs(true)]);
      renderPathbar();
      renderView();
      maybeWarnStorage();
      void initSync(); // pull + merge the structure from other machines
      void maybeWarnSyncSegments(); // nudge to prune the WAL when it grows large
      break;
    case "awaiting_code":
      showAuthStep("code");
      break;
    case "awaiting_password":
      showAuthStep("password");
      break;
    default:
      showShell("auth");
      showAuthStep("credentials");
  }
}

function showAuthStep(step) {
  showShell("auth");
  $("#auth-credentials").hidden = step !== "credentials";
  $("#auth-phone").hidden = step !== "phone";
  $("#auth-code").hidden = step !== "code";
  $("#auth-password").hidden = step !== "password";
  $("#auth-error").hidden = true;
}

export function bindAuthForms() {
  bindAuthForm("#auth-credentials", async (fd) => {
    await api.auth.setCredentials(Number(fd.get("api_id")), fd.get("api_hash"));
    showAuthStep("phone");
  });
  bindAuthForm("#auth-phone", async (fd) => {
    await api.auth.start(fd.get("phone"));
    showAuthStep("code");
  });
  bindAuthForm("#auth-code", async (fd) => {
    const res = await api.auth.code(fd.get("code"));
    if (res.state === "awaiting_password") showAuthStep("password");
    else await refreshAuth();
  });
  bindAuthForm("#auth-password", async (fd, form) => {
    await api.auth.password(fd.get("password"));
    form.reset();
    await refreshAuth();
  });
}

function bindAuthForm(selector, handler) {
  const form = $(selector);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = form.querySelector('button[type="submit"]');
    if (form.dataset.busy === "1") return;
    form.dataset.busy = "1";
    if (btn) btn.disabled = true;
    $("#auth-error").hidden = true;
    try {
      await handler(new FormData(form), form);
    } catch (e) {
      const el = $("#auth-error");
      el.textContent = e.message || String(e);
      el.hidden = false;
    } finally {
      form.dataset.busy = "0";
      if (btn) btn.disabled = false;
    }
  });
}

export async function onLogout() {
  await api.auth.logout();
  // Logout clears the local passcode server-side; mirror that in memory so no
  // stale auto-lock fires and the next launch goes straight to the login page.
  state.passcodeSet = false;
  state.locked = false;
  state.unlocked = false;
  state.lockTimeoutMinutes = 0;
  state.storageWarned = false;
  state.clipboard = null;
  clearHistory();
  updateLockControls();
  closeAllPopovers();
  await refreshAuth();
}
