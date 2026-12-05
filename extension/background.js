"use strict";

const api = globalThis.browser ?? globalThis.chrome;

const DEFAULTS = {
  serverUrl: "http://127.0.0.1:8765",
  token: "",
  cwd: "/home/sifat",
  timeout: 60,
  shell: "bash",
  mode: "auto", // auto | ask | dry
  autoSend: true,
  enabled: true,
  allowDangerous: false,
  showToasts: true,
  requireFocus: false,
  replayOnReload: false,
  allowAnyHost: false,
};

// Tab id -> timestamp of the run it currently owns. Prevents two open chat
// tabs from executing the same tag twice.
const runningTabs = new Map();
const LOCK_MS = 120000;

// Hard stops. These never run unless allowDangerous is checked.
const DANGEROUS = [
  /\brm\s+[^\n]*--no-preserve-root/,
  /\bmkfs(\.[a-z0-9]+)?\b/,
  /\bdd\b[^\n]*\bof=\/dev\/(sd|nvme|hd|vd|xvd)/,
  />\s*\/dev\/(sd|nvme|hd|vd|xvd)/,
  /\b(shutdown|reboot|poweroff|halt)\b/,
  /\bchmod\s+(-R\s+)?777\s+\/(\s|$)/,
  /\b(shred|wipefs)\b/,
];

async function getSettings() {
  const stored = await api.storage.local.get(DEFAULTS);
  return { ...DEFAULTS, ...stored };
}

/* ------------------------------------------------------- host permissions */

// Firefox MV3 treats host_permissions as OPTIONAL: they are listed in the
// manifest but start ungranted (MDN: "most browsers treat host_permissions as
// optional"). While ungranted, manifest content_scripts DO NOT INJECT AT ALL —
// the extension looks installed and completely dead until the user visits
// about:addons or clicks the toolbar icon (activeTab, which lasts one tab and
// dies on restart).
//
// Verified in this profile: userPermissions.origins was [], so muse.ai was never
// granted, and Watcher only worked after the icon was clicked.
const REQUIRED_ORIGINS = ["*://*.muse.ai/*", "http://127.0.0.1/*", "http://localhost/*"];

async function hasHosts() {
  try {
    return await api.permissions.contains({ origins: REQUIRED_ORIGINS });
  } catch {
    return false;
  }
}

/**
 * After a grant, already-open tabs do NOT get the manifest content script
 * retroactively. Inject it by hand so the fix takes effect without an F5.
 * content.js is idempotent enough: it guards on settings and stamps rows.
 */
async function injectIntoOpenTabs() {
  if (!api.scripting?.executeScript) return { injected: 0, error: "no scripting API" };
  let injected = 0;
  try {
    const tabs = await api.tabs.query({ url: ["*://*.muse.ai/*"] });
    for (const tab of tabs) {
      if (!tab.id) continue;
      try {
        await api.scripting.executeScript({ target: { tabId: tab.id }, files: ["content.js"] });
        injected += 1;
      } catch {
        /* privileged page, or the tab closed mid-loop */
      }
    }
  } catch (e) {
    return { injected, error: String(e?.message || e) };
  }
  return { injected };
}

// Keep the badge honest: "!" means the extension cannot run on any site.
async function refreshPermissionBadge() {
  const ok = await hasHosts();
  try {
    if (api.action?.setBadgeText) {
      await api.action.setBadgeText({ text: ok ? "" : "!" });
      await api.action.setBadgeBackgroundColor?.({ color: ok ? "#3ddc84" : "#ff6b6b" });
      await api.action.setTitle?.({
        title: ok ? "Watcher" : "Watcher — grant site access in the popup",
      });
    }
  } catch {
    /* badge is cosmetic */
  }
  return ok;
}

api.runtime.onInstalled?.addListener(() => refreshPermissionBadge());
api.runtime.onStartup?.addListener(() => refreshPermissionBadge());
api.permissions?.onAdded?.addListener(async (perms) => {
  await refreshPermissionBadge();
  if ((perms.origins || []).length) await injectIntoOpenTabs();
});
api.permissions?.onRemoved?.addListener(() => refreshPermissionBadge());

function checkDangerous(command) {
  for (const re of DANGEROUS) {
    if (re.test(command)) return re.source;
  }
  return null;
}

/**
 * Send a raw tag string to /tag. The server parses and dispatches it, so the
 * extension never needs to know what tags exist.
 */
async function runTag({ tag, cwd, timeout }) {
  const s = await getSettings();
  if (!s.enabled) return { ok: false, error: "watcher is disabled" };
  if (typeof tag !== "string" || !tag.trim()) return { ok: false, error: "empty tag" };

  if (!s.allowDangerous) {
    const hit = checkDangerous(tag);
    if (hit) {
      return { ok: false, error: `blocked by watcher (dangerous pattern: ${hit})` };
    }
  }

  const base = String(s.serverUrl || "").replace(/\/+$/, "");
  if (!base) return { ok: false, error: "no server URL configured" };
  if (!s.token) return { ok: false, error: "no token configured — open the Watcher popup" };

  const limit = Number(timeout ?? s.timeout) || 60;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), (limit + 15) * 1000);

  try {
    const res = await fetch(`${base}/tag`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${s.token}`,
      },
      body: JSON.stringify({
        tag,
        cwd: cwd || s.cwd || undefined,
        timeout: limit,
        shell: s.shell || undefined,
      }),
      signal: controller.signal,
    });

    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      return { ok: false, error: data?.error || `server returned HTTP ${res.status}` };
    }
    return data;
  } catch (err) {
    const msg = err?.name === "AbortError"
      ? `request aborted after ${limit + 15}s`
      : String(err?.message || err);
    return { ok: false, error: `cannot reach ${base} — ${msg}` };
  } finally {
    clearTimeout(timer);
  }
}

async function execute({ command, cwd, timeout }) {
  const s = await getSettings();
  if (!s.enabled) return { ok: false, error: "watcher is disabled" };

  if (!s.allowDangerous) {
    const hit = checkDangerous(command);
    if (hit) {
      return { ok: false, error: `blocked by watcher (dangerous pattern: ${hit})` };
    }
  }

  const base = String(s.serverUrl || "").replace(/\/+$/, "");
  if (!base) return { ok: false, error: "no server URL configured" };
  if (!s.token) return { ok: false, error: "no token configured — open the Watcher popup" };

  const limit = Number(timeout ?? s.timeout) || 60;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), (limit + 15) * 1000);

  try {
    const res = await fetch(`${base}/execute`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${s.token}`,
      },
      body: JSON.stringify({
        command,
        cwd: cwd || s.cwd || undefined,
        timeout: limit,
        shell: s.shell || undefined,
      }),
      signal: controller.signal,
    });

    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      return { ok: false, error: data?.error || `server returned HTTP ${res.status}` };
    }
    return { ok: true, result: data };
  } catch (err) {
    const msg = err?.name === "AbortError"
      ? `request aborted after ${limit + 15}s`
      : String(err?.message || err);
    return { ok: false, error: `cannot reach ${base} — ${msg}` };
  } finally {
    clearTimeout(timer);
  }
}

api.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === "watcher:settings") {
    getSettings()
      .then((settings) => sendResponse({ ok: true, settings }))
      .catch((e) => sendResponse({ ok: false, error: String(e) }));
    return true;
  }

  if (msg?.type === "watcher:execute") {
    const tabId = _sender?.tab?.id;

    // Refuse if another tab is mid-run; the same tab may only have one at a time.
    const now = Date.now();
    for (const [id, at] of runningTabs) {
      if (now - at > LOCK_MS) runningTabs.delete(id);
    }
    if (runningTabs.size > 0 && !(tabId != null && runningTabs.size === 1 && runningTabs.has(tabId))) {
      sendResponse({ ok: false, error: "another tab is already running a command" });
      return true;
    }

    if (tabId != null) runningTabs.set(tabId, now);
    execute(msg.payload || {})
      .catch((e) => ({ ok: false, error: String(e) }))
      .then((res) => {
        // Release before responding: .finally() runs after this continuation,
        // which would leave the lock held for a moment after the caller
        // already has its answer.
        if (tabId != null) runningTabs.delete(tabId);
        sendResponse(res);
      });
    return true;
  }

  if (msg?.type === "watcher:tag") {
    const tabId = _sender?.tab?.id;
    const now = Date.now();
    for (const [id, at] of runningTabs) {
      if (now - at > LOCK_MS) runningTabs.delete(id);
    }
    if (
      runningTabs.size > 0 &&
      !(tabId != null && runningTabs.size === 1 && runningTabs.has(tabId))
    ) {
      sendResponse({ ok: false, error: "another tab is already running a command" });
      return true;
    }
    if (tabId != null) runningTabs.set(tabId, now);
    runTag(msg.payload || {})
      .catch((e) => ({ ok: false, error: String(e) }))
      .then((res) => {
        if (tabId != null) runningTabs.delete(tabId);
        sendResponse(res);
      });
    return true;
  }

  if (msg?.type === "watcher:cancelAll") {
    runningTabs.clear();
    sendResponse({ ok: true });
    return true;
  }

  if (msg?.type === "watcher:permissions") {
    (async () => {
      const granted = await hasHosts();
      sendResponse({ ok: true, granted, required: REQUIRED_ORIGINS });
    })();
    return true;
  }

  if (msg?.type === "watcher:grant") {
    (async () => {
      // permissions.request MUST run from a user gesture — the popup click is
      // that gesture. Calling it from the background alone would throw.
      // Firefox allows re-requesting a host already declared in host_permissions.
      let granted = false;
      try {
        granted = await api.permissions.request({ origins: REQUIRED_ORIGINS });
      } catch (e) {
        sendResponse({ ok: false, error: String(e?.message || e) });
        return;
      }
      await refreshPermissionBadge();
      const inj = granted ? await injectIntoOpenTabs() : { injected: 0 };
      sendResponse({ ok: true, granted, injected: inj.injected, injectError: inj.error });
    })();
    return true;
  }

  if (msg?.type === "watcher:ping") {
    (async () => {
      const s = await getSettings();
      const base = String(s.serverUrl || "").replace(/\/+$/, "");
      const started = Date.now();
      try {
        const res = await fetch(`${base}/health`, { cache: "no-store" });
        const body = await res.json().catch(() => ({}));
        sendResponse({ ok: res.ok, status: res.status, body, ms: Date.now() - started });
      } catch (e) {
        sendResponse({ ok: false, error: String(e?.message || e) });
      }
    })();
    return true;
  }

  return false;
});
