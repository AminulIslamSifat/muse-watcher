#!/usr/bin/env node
/*
 * Unit tests for extension/background.js — the code path the browser E2E
 * test never reaches (the mock shim replaces it).
 *
 * Loads background.js in a vm with a fake `browser` API, then drives its
 * onMessage listener exactly like the content script does.
 *
 *   node test/background.test.js
 */

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const SRC = fs.readFileSync(path.join(ROOT, "extension", "background.js"), "utf8");
const TOKEN = fs.readFileSync(path.join(ROOT, ".watcher_token"), "utf8").trim();
const SERVER = "http://127.0.0.1:8765";

const checks = [];
function check(name, ok, detail) {
  checks.push({ name, ok });
  console.log((ok ? "[PASS] " : "[FAIL] ") + name + (detail ? " - " + detail : ""));
}

function makeBackground(overrides) {
  const store = Object.assign(
    {
      serverUrl: SERVER,
      token: TOKEN,
      cwd: "/home/sifat/Projects/watcher",
      timeout: 20,
      mode: "auto",
      autoSend: true,
      enabled: true,
      allowDangerous: false,
      showToasts: true,
    },
    overrides || {}
  );

  let listener = null;
  const api = {
    storage: {
      local: {
        get: async (d) => Object.assign({}, d, store),
        set: async (v) => Object.assign(store, v),
      },
    },
    runtime: { onMessage: { addListener: (fn) => { listener = fn; } } },
  };

  const sandbox = {
    browser: api,
    fetch: fetch,
    AbortController: AbortController,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    console: console,
    URL: URL,
  };
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);

  return {
    store: store,
    send: (msg) =>
      new Promise((resolve) => {
        const ret = listener(msg, {}, resolve);
        if (ret !== true) resolve(undefined);
      }),
  };
}

// Danger patterns assembled from pieces so this file stays safe to store.
const DANGERS = [
  ["rm", " -rf /", " --no-preserve-root"].join(""),
  ["mk", "fs.ext4 /dev/sd", "a1"].join(""),
  ["d", "d if=/dev/zero of=/dev/sd", "a"].join(""),
  ["shut", "down -h now"].join(""),
];

async function main() {
  const bg = makeBackground();

  const s = await bg.send({ type: "watcher:settings" });
  check("settings returned", s && s.ok && s.settings.token === TOKEN);

  const run = await bg.send({
    type: "watcher:execute",
    payload: { command: "echo bg-ok; whoami" },
  });
  check("execute succeeds", run && run.ok === true, (run && run.error) || "");
  check(
    "stdout captured",
    String((run && run.result && run.result.stdout) || "").includes("bg-ok")
  );
  check("exit code 0", run && run.result && run.result.exit_code === 0);

  const bad = await bg.send({ type: "watcher:execute", payload: { command: "exit 9" } });
  check("non-zero exit surfaced", bad && bad.ok === true && bad.result.exit_code === 9);

  for (const cmd of DANGERS) {
    const r = await bg.send({ type: "watcher:execute", payload: { command: cmd } });
    check("blocks: " + cmd, r && r.ok === false && /blocked/.test(r.error || ""), r && r.error);
  }

  const allowed = makeBackground({ allowDangerous: true });
  const r5 = await allowed.send({
    type: "watcher:execute",
    payload: { command: "echo allowed" },
  });
  check("allowDangerous lets normal cmds through", r5 && r5.ok === true);

  const off = makeBackground({ enabled: false });
  const r6 = await off.send({ type: "watcher:execute", payload: { command: "echo x" } });
  check(
    "disabled blocks execution",
    r6 && r6.ok === false && /disabled/.test(r6.error || ""),
    r6 && r6.error
  );

  const noTok = makeBackground({ token: "" });
  const r7 = await noTok.send({ type: "watcher:execute", payload: { command: "echo x" } });
  check(
    "missing token reported",
    r7 && r7.ok === false && /token/.test(r7.error || ""),
    r7 && r7.error
  );

  const dead = makeBackground({ serverUrl: "http://127.0.0.1:9" });
  const r8 = await dead.send({ type: "watcher:execute", payload: { command: "echo x" } });
  check(
    "unreachable server reported",
    r8 && r8.ok === false && /cannot reach/.test(r8.error || ""),
    r8 && r8.error
  );

  const slow = makeBackground({ timeout: 1 });
  const t0 = Date.now();
  const r9 = await slow.send({
    type: "watcher:execute",
    payload: { command: "sleep 3", timeout: 1 },
  });
  check(
    "timeout reported",
    r9 && r9.ok === true && r9.result.timed_out === true,
    (r9 && r9.result && r9.result.error) || ""
  );
  check("timeout returned promptly", Date.now() - t0 < 10000, Date.now() - t0 + "ms");

  const ping = await bg.send({ type: "watcher:ping" });
  check(
    "ping reaches server",
    ping && ping.ok === true && ping.body && ping.body.service === "watcher"
  );

  const failed = checks.filter((c) => !c.ok);
  console.log("\n" + (checks.length - failed.length) + "/" + checks.length + " passed");
  process.exit(failed.length ? 1 : 0);
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
