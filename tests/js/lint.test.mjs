import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const UI_DIR = path.resolve(HERE, "..", "..", "src", "corbula", "ui");
const SCRIPTS_DIR = path.join(UI_DIR, "scripts");
const INDEX_HTML = path.join(UI_DIR, "index.html");
const APP_CSS = path.join(UI_DIR, "styles", "app.css");
const FONTS_DIR = path.join(UI_DIR, "fonts");

const ALLOWED_EXTERNAL_HREFS = new Set([
  "https://core.telegram.org/api/obtaining_api_id",
  "https://core.telegram.org/api/terms",
  "https://telegram.org/tos",
  "https://github.com/marcotag93",
  "https://github.com/marcotag93/Corbula",
]);

const FROZEN_DOM_IDS = [
  // Auth & Lock
  "auth-shell",
  "auth-bg",
  "auth-credentials",
  "auth-phone",
  "auth-code",
  "auth-password",
  "auth-error",
  "lock-shell",
  "lock-form",
  "lock-error",
  "quick-lock",
  // Navigation, Content & Broken Links (F-01, F-02, F-06)
  "app-shell",
  "headerbar",
  "toggle-sidebar",
  "toggle-inspector",
  "back",
  "forward",
  "pathbar",
  "search",
  "sidebar",
  "sidebar-resizer",
  "sb-places",
  "folders",
  "folders-empty",
  "sidebar-new-folder",
  "smart-views",
  "smart-views-empty",
  "sidebar-new-smart-view",
  "sidebar-tags",
  "dialogs",
  "channels-show-hidden",
  "view-title",
  "view-subtitle",
  "sort-chip",
  "sort-label",
  "filter-wrap",
  "filter-chip",
  "filter-pop",
  "filter-min",
  "filter-max",
  "filter-tags-wrap",
  "filter-tags",
  "filter-save-smart",
  "filter-clear",
  "save-smart-view",
  "refresh-folder",
  "upload-here",
  "broken-banner",
  "broken-banner-text",
  "broken-details-toggle",
  "broken-cleanup",
  "broken-details",
  "details-head",
  "view",
  "empty",
  "inspector",
  // Status bar, Sync & Transfers (F-03, F-05, F-08)
  "statusbar",
  "status-count",
  "status-selection-sep",
  "status-selection",
  "status-size",
  "sync-btn",
  "sync-dot",
  "sync-label",
  "transfers-wrap",
  "transfers-btn",
  "transfers-label",
  "transfers-pop",
  "transfers-clear",
  "transfers-list",
  "zoom-slider",
  // Preferences, Security & F-08 Sync (CR-031, F-04, F-07, F-08)
  "security-modal",
  "pref-tab-security",
  "pref-tab-playback",
  "pref-tab-sync",
  "pref-tab-storage",
  "pref-panel-security",
  "pref-panel-playback",
  "pref-panel-sync",
  "pref-panel-storage",
  "sec-open-health",
  "sec-passcode-status",
  "sec-current-wrap",
  "sec-current",
  "sec-new",
  "sec-confirm",
  "sec-save-passcode",
  "sec-disable-passcode",
  "sec-lock-row",
  "sec-lock-timeout",
  "sec-login-days",
  "sec-login-last",
  "sec-storage-limit",
  "sec-storage-usage",
  "sec-player-status",
  "sec-preferred-player",
  "sec-player-meta",
  "sec-mount-status",
  "sec-auto-mount",
  "sec-mount-meta",
  "sec-sync-status",
  "sec-sync-enabled",
  "sec-sync-device",
  "sec-sync-channel",
  "sec-sync-auto-create-wrap",
  "sec-sync-auto-create",
  "sec-sync-auto-gc",
  "sec-sync-auto-gc-status",
  "sec-sync-auto-gc-note",
  "sec-sync-warn-wrap",
  "sec-sync-warn",
  "sec-sync-now",
  "sec-sync-prune",
  "sec-sync-meta",
  "sec-sync-prune-panel",
  "sec-sync-enc-status",
  "sec-sync-passphrase",
  "sec-sync-passphrase-confirm",
  "sec-sync-enc-save",
  "sec-sync-enc-disable",
  "sec-sync-reset-epoch",
  "sec-error",
  "sec-save",
  // Modals, Menus, Health & Viewer (CR-031, F-07)
  "context-menu",
  "context-submenu",
  "toasts",
  "modal-root",
  "modal-title",
  "modal-description",
  "modal-label",
  "modal-input",
  "modal-meta",
  "modal-save",
  "about-modal",
  "about-version",
  "about-update-status",
  "about-update-btn",
  "about-health-btn",
  "health-modal",
  "health-meta",
  "health-rows",
  "health-error",
  "health-refresh",
  "health-copy",
  "update-modal",
  "update-title",
  "update-versions",
  "update-summary",
  "update-warning",
  "update-notes",
  "update-progress-wrap",
  "update-progress",
  "update-progress-meta",
  "update-error",
  "update-cancel",
  "update-open-release",
  "update-install",
  "viewer",
  "viewer-title",
  "viewer-tracks",
  "viewer-open-vlc",
  "viewer-open-frame",
  "viewer-open-mpv",
  "viewer-open-iina",
  "viewer-download",
  "viewer-close",
  "viewer-hint",
  "viewer-hint-vlc",
  "viewer-hint-frame",
  "viewer-hint-mpv",
  "viewer-hint-iina",
  "viewer-hint-dismiss",
  "viewer-body",
];

const REQUIRED_LOCAL_FONTS = [
  "manrope-latin-ext.woff2",
  "manrope-latin.woff2",
  "jetbrains-mono-latin-ext.woff2",
  "jetbrains-mono-latin.woff2",
];

function listScriptFiles() {
  return fs
    .readdirSync(SCRIPTS_DIR)
    .filter((f) => f.endsWith(".js"))
    .sort();
}

test("all UI ES modules pass Node syntax check", () => {
  const files = listScriptFiles();
  assert.ok(files.length >= 14, `expected UI scripts, found ${files.length}`);
  for (const name of files) {
    const source = fs.readFileSync(path.join(SCRIPTS_DIR, name), "utf8");
    execFileSync(process.execPath, ["--input-type=module", "--check"], {
      input: source,
      stdio: ["pipe", "pipe", "pipe"],
    });
  }
});

test("all /scripts/ imports resolve to existing files", () => {
  const files = new Set(listScriptFiles());
  const importRe = /(?:from\s+|import\s*\()\s*["'](\/scripts\/[^"']+)["']/g;
  for (const name of files) {
    const source = fs.readFileSync(path.join(SCRIPTS_DIR, name), "utf8");
    for (const match of source.matchAll(importRe)) {
      const target = match[1].slice("/scripts/".length);
      assert.ok(files.has(target), `${name} imports missing module ${match[1]}`);
    }
  }
});

test("UI scripts contain no stale TODO markers, eval, dynamic innerHTML, or dead theme calls", () => {
  for (const name of listScriptFiles()) {
    const source = fs.readFileSync(path.join(SCRIPTS_DIR, name), "utf8");
    assert.ok(!source.includes("##TODO"), `${name} contains stale ##TODO marker`);
    assert.ok(!/\beval\s*\(/.test(source), `${name} contains eval()`);
    assert.ok(!/\bnew\s+Function\s*\(/.test(source), `${name} contains new Function()`);
    assert.ok(
      !/\.innerHTML\s*=\s*`[^`]*\$\{/.test(source),
      `${name} uses interpolated template literal in innerHTML`,
    );
    if (name === "inspector.js" || name === "updates.js") {
      assert.ok(!/\.innerHTML\b/.test(source), `${name} must build DOM without innerHTML`);
    }
    assert.ok(!source.includes("/settings/theme"), `${name} references removed /settings/theme`);
  }
});

test("index.html preserves CSRF <head>, strict self CSP, no inline handlers, and frozen DOM contracts", () => {
  const html = fs.readFileSync(INDEX_HTML, "utf8");

  // Required verbatim by app.py:_RevalidatingStaticFiles to inject corbula-token.
  const headMatches = html.match(/<head>/g) || [];
  assert.equal(headMatches.length, 1, "index.html must contain a single literal <head> tag");

  // No inline <style> blocks or inline event handler attributes.
  assert.ok(!/<style[\s>]/i.test(html), "index.html must not contain inline <style> tags");
  for (const tagMatch of html.matchAll(/<([a-z][a-z0-9-]*)\b([^>]*)>/gi)) {
    const tag = tagMatch[1].toLowerCase();
    const attrs = tagMatch[2];
    assert.ok(
      !/\son[a-z]+\s*=/i.test(attrs),
      `index.html <${tag}> must not use inline event handlers`,
    );
    for (const urlMatch of attrs.matchAll(
      /\b(?:href|src|action|poster|data)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/gi,
    )) {
      const value = (urlMatch[1] ?? urlMatch[2] ?? urlMatch[3] ?? "").trim();
      if (/^(?:https?:|\/\/)/i.test(value)) {
        assert.equal(
          tag,
          "a",
          `index.html <${tag}> must not reference external URL ${value}`,
        );
        assert.ok(
          ALLOWED_EXTERNAL_HREFS.has(value),
          `index.html <a> references unexpected external URL ${value}`,
        );
        const relMatch = attrs.match(/\brel\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/i);
        const relTokens = new Set(
          (relMatch?.[1] ?? relMatch?.[2] ?? relMatch?.[3] ?? "")
            .toLowerCase()
            .split(/\s+/)
            .filter(Boolean),
        );
        assert.ok(
          relTokens.has("noopener") && relTokens.has("noreferrer"),
          `external <a> ${value} must declare rel="noopener noreferrer"`,
        );
      }
    }
  }

  // Every <script> tag must load a local /scripts/ asset with an empty body.
  const scriptMatches = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)];
  assert.ok(scriptMatches.length >= 1, "index.html must include the module entrypoint script");
  for (const [, attrs, body] of scriptMatches) {
    assert.equal(body.trim(), "", "index.html must not contain inline <script> code");
    const srcMatch = attrs.match(/\bsrc\s*=\s*["']([^"']+)["']/i);
    assert.ok(srcMatch, "<script> tag must declare a src attribute");
    assert.ok(
      srcMatch[1].startsWith("/scripts/"),
      `<script> src must be local /scripts/*, got ${srcMatch[1]}`,
    );
  }

  // Collect all IDs and enforce uniqueness plus presence of every frozen contract.
  const seenIds = new Set();
  for (const idMatch of html.matchAll(/\bid\s*=\s*["']([^"']+)["']/g)) {
    const id = idMatch[1];
    assert.ok(!seenIds.has(id), `index.html contains duplicate id="#${id}"`);
    seenIds.add(id);
  }
  for (const id of FROZEN_DOM_IDS) {
    assert.ok(seenIds.has(id), `index.html is missing frozen DOM contract id="#${id}"`);
  }
});

test("app.css keeps self-hosted @font-face fonts and contains no external URLs", () => {
  const css = fs.readFileSync(APP_CSS, "utf8");

  assert.ok(
    !/@import\s+(?:url\(\s*)?["']?(?:https?:|\/\/)/i.test(css),
    "app.css must not use external @import URLs",
  );
  assert.ok(
    !/url\(\s*["']?\s*(?:https?:|\/\/)/i.test(css),
    "app.css must not reference external url(http.../...) resources",
  );

  const fontFaceBlocks = css.match(/@font-face\s*\{[\s\S]*?\}/g) || [];
  assert.ok(
    fontFaceBlocks.length >= REQUIRED_LOCAL_FONTS.length,
    `expected at least ${REQUIRED_LOCAL_FONTS.length} @font-face rules, found ${fontFaceBlocks.length}`,
  );
  for (const fileName of REQUIRED_LOCAL_FONTS) {
    assert.ok(
      css.includes(`/fonts/${fileName}`),
      `app.css must keep local @font-face src /fonts/${fileName}`,
    );
    assert.ok(
      fs.existsSync(path.join(FONTS_DIR, fileName)),
      `bundled font missing on disk: ${fileName}`,
    );
  }
  assert.ok(
    /\.modal-body\s+select\s*\{[^}]*appearance\s*:\s*none/s.test(css),
    "app.css must preserve appearance: none on .modal-body select for WebKitGTK",
  );
  assert.ok(
    /\.viewer-track-select\s+select\s*\{[^}]*appearance\s*:\s*none/s.test(css),
    "app.css must preserve appearance: none on .viewer-track-select select for WebKitGTK",
  );
  assert.ok(
    !/transition\s*:\s*all\b/i.test(css),
    "app.css must list explicit transition properties instead of transition: all",
  );
  assert.ok(
    /\.modal-body\s+input:not\(\[type="checkbox"\]\):focus/.test(css),
    "app.css must exclude checkboxes from .modal-body input:focus outline:none so :focus-visible stays visible",
  );
  assert.ok(
    /@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)/i.test(css),
    "app.css must honor prefers-reduced-motion: reduce",
  );

  // Confirm #modal-root stacks above .modal-root (e.g. Reset epoch over Preferences).
  const baseZ = Number(css.match(/\.modal-root\s*\{[^}]*z-index\s*:\s*(\d+)/s)?.[1] || 0);
  const confirmZ = Number(css.match(/#modal-root\s*\{[^}]*z-index\s*:\s*(\d+)/s)?.[1] || 0);
  assert.ok(
    confirmZ > baseZ,
    `#modal-root z-index (${confirmZ}) must exceed .modal-root z-index (${baseZ})`,
  );

  // Squared desktop geometry & no decorative glassmorphism / pill / wide-shadow slop.
  assert.ok(
    !/border-radius\s*:\s*999px\b/i.test(css),
    "app.css must use squared boxes instead of 999px pill radii",
  );
  assert.ok(
    !/backdrop-filter\s*:/i.test(css),
    "app.css must not use decorative backdrop-filter glassmorphism",
  );
  assert.ok(
    !/(?:radial-gradient|repeating-linear-gradient)\s*\(/i.test(css),
    "app.css must use flat matte surfaces without decorative radial/striped gradients",
  );
  for (const rTok of ["r-sm", "r", "r-lg"]) {
    const m = css.match(new RegExp(`--${rTok}\\s*:\\s*(\\d+(?:\\.\\d+)?)px\\b`));
    assert.ok(m, `app.css missing radius token --${rTok}`);
    assert.ok(
      Number(m[1]) <= 3,
      `--${rTok} (${m[1]}px) must stay squared (<= 3px)`,
    );
  }
  for (const shMatch of css.matchAll(/box-shadow\s*:\s*([^;]+);/gi)) {
    const val = shMatch[1];
    const blurMatch = val.match(/(?:^|\s)-?\d+(?:\.\d+)?px\s+-?\d+(?:\.\d+)?px\s+(\d+(?:\.\d+)?)px/);
    if (blurMatch) {
      assert.ok(
        Number(blurMatch[1]) <= 12,
        `box-shadow blur (${blurMatch[1]}px) should stay tight and crisp: ${val}`,
      );
    }
  }

  // WCAG 2.1 AA contrast (>= 4.5:1) for text tokens on matte charcoal surfaces.
  const tokenHex = (name) => {
    const m = css.match(new RegExp(`--${name}\\s*:\\s*(#[0-9a-fA-F]{6})\\b`));
    assert.ok(m, `app.css missing color token --${name}`);
    return m[1];
  };
  const luminance = (hex) => {
    const rgb = [0, 2, 4].map((i) => {
      const c = parseInt(hex.slice(1 + i, 3 + i), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2];
  };
  const contrast = (fg, bg) => {
    const [l1, l2] = [luminance(fg), luminance(bg)].sort((a, b) => b - a);
    return (l1 + 0.05) / (l2 + 0.05);
  };
  const surfaces = ["bg-rail", "bg", "panel", "card", "surface-bar", "surface-hover"].map(tokenHex);
  for (const fgName of ["tx", "mut", "faint", "accent", "destructive"]) {
    const fg = tokenHex(fgName);
    for (const bg of surfaces) {
      const ratio = contrast(fg, bg);
      assert.ok(
        ratio >= 4.5,
        `WCAG AA contrast failed for --${fgName} (${fg}) on ${bg}: ${ratio.toFixed(2)}:1 < 4.5:1`,
      );
    }
  }
});

test("index.html meets Phase 6 accessibility & ARIA structural contracts", () => {
  const html = fs.readFileSync(INDEX_HTML, "utf8");

  // Every <button> must declare an explicit type to prevent unintended form submits.
  for (const m of html.matchAll(/<button\b([^>]*)>/gi)) {
    const attrs = m[1];
    assert.ok(
      /\btype\s*=\s*["'](?:button|submit|reset)["']/i.test(attrs),
      `index.html <button${attrs}> is missing an explicit type attribute`,
    );
  }

  // Distinct landmark labels, viewer dialog semantics, Preferences tablist, and alert live regions.
  assert.match(html, /<aside\b[^>]*id="sidebar"[^>]*aria-label="[^"]+"/);
  assert.match(html, /<aside\b[^>]*id="inspector"[^>]*aria-label="[^"]+"/);
  assert.match(
    html,
    /<div\b[^>]*class="viewer-frame"[^>]*role="dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="viewer-title"/,
  );
  assert.match(
    html,
    /<div\b[^>]*id="sidebar-resizer"[^>]*role="separator"[^>]*aria-orientation="vertical"/,
  );
  assert.match(html, /role="tablist"/);
  assert.equal((html.match(/role="tab"/g) || []).length, 4);
  assert.equal((html.match(/role="tabpanel"/g) || []).length, 4);
  for (const errId of ["auth-error", "lock-error", "sec-error", "health-error", "update-error"]) {
    assert.match(
      html,
      new RegExp(`id="${errId}"[^>]*role="alert"`),
      `#${errId} must declare role="alert"`,
    );
  }
});
