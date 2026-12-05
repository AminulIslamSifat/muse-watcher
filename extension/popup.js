"use strict";

const api = globalThis.browser ?? globalThis.chrome;

const FIELDS = {
  serverUrl: "value",
  token: "value",
  mode: "value",
  cwd: "value",
  timeout: "number",
  shell: "value",
  enabled: "checked",
  autoSend: "checked",
  requireFocus: "checked",
  showToasts: "checked",
  allowDangerous: "checked",
  replayOnReload: "checked",
  allowAnyHost: "checked",
  debug: "checked",
  selectorComposer: "value",
  selectorSendButton: "value",
  selectorMessage: "value",
};

const DEFAULTS = {
  serverUrl: "http://127.0.0.1:8765",
  token: "",
  mode: "auto",
  cwd: "/home/sifat",
  timeout: 60,
  shell: "bash",
  enabled: true,
  autoSend: true,
  requireFocus: false,
  showToasts: true,
  allowDangerous: false,
  replayOnReload: false,
  allowAnyHost: false,
  debug: false,
  selectorComposer: "",
  selectorSendButton: "",
  selectorMessage: "",
};

const $ = (id) => document.getElementById(id);

function setStatus(text, state) {
  $("statusText").textContent = text;
  $("dot").className = "dot" + (state ? " " + state : "");
}

function flash(text, title) {
  const el = $("saveState");
  el.textContent = text;
  el.title = title || text;
  clearTimeout(flash._t);
  flash._t = setTimeout(() => {
    el.textContent = "";
    el.title = "";
  }, 3000);
}

/* ------------------------------------------------------------------- tabs */

const TABS = [
  ["tab-connect", "panel-connect"],
  ["tab-behave", "panel-behave"],
  ["tab-advanced", "panel-advanced"],
];

function selectTab(which) {
  for (const [tabId, panelId] of TABS) {
    const on = tabId === which;
    $(tabId).setAttribute("aria-selected", String(on));
    $(panelId).hidden = !on;
  }
}

for (const [tabId] of TABS) {
  $(tabId).addEventListener("click", () => selectTab(tabId));
}

/* ---------------------------------------------------------------- storage */

async function load() {
  let data;
  try {
    const stored = await api.storage.local.get(DEFAULTS);
    data = { ...DEFAULTS, ...stored };
  } catch (e) {
    data = { ...DEFAULTS };
    flash("Could not read stored settings");
  }
  for (const [id, kind] of Object.entries(FIELDS)) {
    const el = $(id);
    if (!el) continue;
    if (kind === "checked") el.checked = Boolean(data[id]);
    else el.value = data[id] ?? "";
  }
  if (!data.token) flash("No token set", "Paste a token from ~/Projects/watcher/.watcher_token");
  updateShellHint();
  return data;
}

function read() {
  const data = {};
  for (const [id, kind] of Object.entries(FIELDS)) {
    const el = $(id);
    if (!el) continue;
    if (kind === "checked") data[id] = el.checked;
    else if (kind === "number") {
      const n = Number(el.value);
      data[id] = Number.isFinite(n) ? Math.min(600, Math.max(1, n)) : DEFAULTS.timeout;
    } else data[id] = el.value.trim();
  }
  return data;
}

async function save(quiet) {
  const data = read();
  if (data.serverUrl && !/^https?:\/\//.test(data.serverUrl)) {
    setStatus("URL must start with http:// or https://", "down");
    return false;
  }
  try {
    await api.storage.local.set(data);
  } catch (e) {
    setStatus("Save failed", "down");
    return false;
  }
  await broadcast({ type: "watcher:settingsChanged" });
  if (!quiet) {
    flash("Saved");
    setStatus("Saved", "up");
    setTimeout(ping, 120);
  }
  return true;
}

async function broadcast(msg) {
  try {
    const tabs = await api.tabs.query({});
    for (const tab of tabs) {
      if (!tab.id) continue;
      api.tabs.sendMessage(tab.id, msg).catch(() => {});
    }
  } catch {
    /* no tabs permission beyond active tab */
  }
}

/* ------------------------------------------------------------------- ping */

async function ping() {
  setStatus("Checking…", "busy");
  $("statServer").textContent = "…";
  $("statLatency").textContent = "…";
  try {
    const res = await api.runtime.sendMessage({ type: "watcher:ping" });
    if (res?.ok) {
      setStatus("Connected", "up");
      $("statServer").textContent = "Online";
      $("statLatency").textContent = res.ms + " ms";
    } else {
      setStatus(res?.error ? "Unreachable" : "No connection", "down");
      $("statServer").textContent = "Offline";
      $("statLatency").textContent = "—";
    }
  } catch (e) {
    setStatus("Background error", "down");
    $("statServer").textContent = "Offline";
    $("statLatency").textContent = "—";
  }
}

/* ------------------------------------------------------------ tab status */

async function refreshTabStatus() {
  try {
    const [tab] = await api.tabs.query({ active: true, currentWindow: true });
    if (!tab) return;
    const host = tab.url ? new URL(tab.url).hostname : "";
    let res = null;
    try {
      res = await api.tabs.sendMessage(tab.id, { type: "watcher:status" });
    } catch {
      res = null;
    }

    if (res?.ok) {
      $("statHost").textContent = res.host || host || "—";
      $("statHandled").textContent = String(res.handled ?? 0);
      $("tabHint").textContent =
        (res.streaming ? "Reply is generating — waiting. " : "") +
        (res.busy ? "Running a command. " : "") +
        (res.hasComposer ? "Composer found." : "Composer not found on this page.");
    } else {
      $("statHost").textContent = host || "—";
      $("statHandled").textContent = "—";
      $("tabHint").textContent = "Watcher is not active on this tab.";
    }
  } catch {
    /* ignore */
  }
}

/* --------------------------------------------------------------- actions */

$("save").addEventListener("click", () => save(false).catch((e) => setStatus(String(e), "down")));
$("ping").addEventListener("click", () => ping().catch(() => {}));
$("rescan").addEventListener("click", async () => {
  await save(true);
  await broadcast({ type: "watcher:rescan" });
  flash("Rescanned");
  refreshTabStatus();
});

$("revealToken").addEventListener("click", () => {
  const el = $("token");
  el.type = el.type === "password" ? "text" : "password";
});

$("copyTokenHint").addEventListener("click", async () => {
  const text = "cat ~/Projects/watcher/.watcher_token";
  try {
    await navigator.clipboard.writeText(text);
    flash("Copied command");
  } catch {
    flash("Run: " + text);
  }
  setStatus("Read the token file, paste above", "");
});

$("clearLedger").addEventListener("click", async () => {
  await api.storage.local.remove("watcher:ledger");
  await broadcast({ type: "watcher:rescan" });
  flash("History cleared");
});

$("resetAll").addEventListener("click", async () => {
  await api.storage.local.set(DEFAULTS);
  await load();
  await broadcast({ type: "watcher:settingsChanged" });
  flash("Reset to defaults");
});

/* Warn when a non-POSIX shell is selected: LLMs default to bash syntax. */
const SHELL_WARN = {
  fish: "fish rejects bash syntax ([[ ]], $(( )), for…do). Muse must write fish commands.",
  zsh: "zsh is mostly bash-compatible, but globbing and word-splitting differ.",
  sh: "sh lacks [[ ]], arrays, and process substitution.",
};

function updateShellHint() {
  const el = $("shellHint");
  const name = ($("shell").value || "").trim().toLowerCase().replace(/^.*\//, "");
  const msg = SHELL_WARN[name];
  if (msg) {
    el.textContent = msg;
    el.hidden = false;
  } else {
    el.hidden = true;
  }
}
$("shell").addEventListener("input", updateShellHint);

/* auto-save on toggle, so the extension feels immediate */
for (const id of ["enabled", "autoSend", "requireFocus", "showToasts", "allowDangerous", "replayOnReload", "allowAnyHost", "debug"]) {
  $(id).addEventListener("change", () => save(true).then(() => flash("Saved")).catch(() => {}));
}

/* ----------------------------------------------------------- site access */

/**
 * Firefox MV3 keeps host_permissions ungranted until the user switches them on.
 * While ungranted the content script never injects, so the whole extension is
 * silent — no errors anywhere, just nothing happening. Checking here turns that
 * invisible state into a visible button.
 */
async function refreshPermissions() {
  const group = $("permGroup");
  if (!group) return null;
  let res = null;
  try {
    res = await api.runtime.sendMessage({ type: "watcher:permissions" });
  } catch {
    res = null;
  }
  if (!res?.ok) {
    group.hidden = true;
    return null;
  }
  group.hidden = Boolean(res.granted);
  return res;
}

const grantBtn = $("grantHosts");
if (grantBtn) {
  grantBtn.addEventListener("click", async () => {
    grantBtn.disabled = true;
    grantBtn.textContent = "Granting…";
    try {
      const res = await api.runtime.sendMessage({ type: "watcher:grant" });
      if (res?.ok && res.granted) {
        $("permHint").textContent = res.injected
          ? `Granted. Injected into ${res.injected} open tab(s) — no reload needed.`
          : "Granted. Reload any open muse.ai tab to activate it.";
        setStatus("Site access granted", "up");
        setTimeout(() => { $("permGroup").hidden = true; }, 2500);
      } else {
        $("permHint").textContent = res?.error
          ? `Could not grant: ${res.error}`
          : "Access was declined. Watcher cannot run without it.";
        grantBtn.disabled = false;
        grantBtn.textContent = "Grant access";
      }
    } catch (e) {
      $("permHint").textContent = `Could not grant: ${e?.message || e}`;
      grantBtn.disabled = false;
      grantBtn.textContent = "Grant access";
    }
    refreshTabStatus();
  });
}

/* ---------------------------------------------------------------- startup */

(async () => {
  await load();
  await refreshPermissions();
  await refreshTabStatus();
  await ping();
  setInterval(refreshTabStatus, 1500);
})();
