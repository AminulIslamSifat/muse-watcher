"use strict";

/*
 * Watcher — content script for muse.ai.
 *
 * Real DOM (verified live, Dec 2026):
 *   composer   textarea[aria-label="Message"]
 *   send       button[aria-label="Send"]        (only exists once text is present)
 *   transcript [role="log"]
 *   messages   direct children of the log; user bubbles contain .ms-auto,
 *              assistant bubbles do not.
 *
 * Flow: find a fresh <execute_command> in the newest assistant message,
 * run it through the local server, fence the output, type it, send it.
 */

const api = globalThis.browser ?? globalThis.chrome;

const SEL = {
  composer: 'textarea[aria-label="Message"]',
  send: 'button[aria-label="Send"]',
  log: '[role="log"]',
  userBubble: ".ms-auto",
  stop: 'button[aria-label*="Stop" i]',
};

// Any supported tag means "there is work here". The server does the parsing,
// so adding a new tag never requires touching the extension.
const TAG_RE =
  /<(?:view_file|list_dir|create_file|edit_file|insert_file|execute_command|execute_bg|check_job|kill_job)\b/i;
const HANDLED_ATTR = "data-watcher-done";

let settings = null;
let busy = false;
let cancelled = false;
let debounceTimer = null;
let observer = null;

/* ------------------------------------------------------------------ settings */

async function loadSettings() {
  const res = await send({ type: "watcher:settings" });
  settings = res?.ok ? res.settings : null;
  return settings;
}

/**
 * Load settings, tolerating a background page that is still waking up.
 *
 * On a cold browser start the content script runs at document_idle while the
 * background event page may not be awake yet, so runtime.sendMessage rejects
 * with "Could not establish connection". Retrying for a few seconds covers
 * that window; the caller must NOT treat a final failure as fatal, because the
 * script can still recover later from a mutation or a message.
 */
async function loadSettingsWithRetry(attempts = 8) {
  for (let i = 0; i < attempts; i++) {
    const s = await loadSettings();
    if (s) return s;
    await sleep(200 * (i + 1)); // 200, 400, 600 ... ~7s total
  }
  return null;
}

/**
 * Message the background script, never throwing.
 *
 * runtime.sendMessage rejects when the extension context has been invalidated —
 * which happens whenever the XPI is replaced while a tab stays open. The old
 * version only caught SYNCHRONOUS throws, so that rejection escaped and blew up
 * init() before the observer was installed: the script died silently and the
 * page looked dead until it was reloaded.
 */
function send(msg) {
  try {
    return Promise.resolve(api.runtime.sendMessage(msg)).catch((e) => ({
      ok: false,
      error: String(e?.message || e),
      dead: isContextDead(e),
    }));
  } catch (e) {
    return Promise.resolve({ ok: false, error: String(e?.message || e), dead: isContextDead(e) });
  }
}

function isContextDead(err) {
  const s = String(err?.message || err || "");
  return /context invalidated|context not found|Extension context/i.test(s);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function storageAvailable() {
  return Boolean(api?.storage?.local);
}

/* ---------------------------------------------------------------------- toast */

const TOASTS = {
  ok: ["#0f2a1c", "#3ddc84"],
  error: ["#2b1114", "#ff6b6b"],
  run: ["#10202b", "#5cc8ff"],
  info: ["#1a1a22", "#b9b9c9"],
};

function toast(text, kind = "info", opts = {}) {
  if (settings && settings.showToasts === false && !opts.force) return null;

  let host = document.getElementById("watcher-toasts");
  if (!host) {
    host = document.createElement("div");
    host.id = "watcher-toasts";
    host.style.cssText =
      "position:fixed;right:16px;bottom:16px;z-index:2147483647;display:flex;" +
      "flex-direction:column;gap:8px;align-items:flex-end;pointer-events:none;" +
      "font:13px/1.45 ui-sans-serif,system-ui,sans-serif";
    document.documentElement.appendChild(host);
  }

  const [bg, fg] = TOASTS[kind] || TOASTS.info;
  const el = document.createElement("div");
  el.style.cssText = [
    `background:${bg}`,
    `color:${fg}`,
    "border:1px solid rgba(255,255,255,.12)",
    "border-radius:10px",
    "padding:9px 12px",
    "max-width:min(460px,80vw)",
    "white-space:pre-wrap",
    "box-shadow:0 8px 28px rgba(0,0,0,.45)",
    "opacity:0",
    "transform:translateY(6px)",
    "transition:opacity .18s,transform .18s",
  ].join(";");

  const label = document.createElement("div");
  label.textContent = text;
  el.appendChild(label);

  if (opts.action) {
    const btn = document.createElement("button");
    btn.textContent = opts.action;
    btn.style.cssText =
      "margin-top:6px;cursor:pointer;background:transparent;color:inherit;" +
      "font:inherit;font-weight:600;border:1px solid currentColor;" +
      "border-radius:6px;padding:3px 9px;opacity:.85";
    btn.addEventListener("click", () => opts.onAction?.());
    el.style.pointerEvents = "auto";
    el.appendChild(btn);
  }

  host.appendChild(el);
  requestAnimationFrame(() => {
    el.style.opacity = "1";
    el.style.transform = "translateY(0)";
  });

  let removed = false;
  const dismiss = () => {
    if (removed) return;
    removed = true;
    el.style.opacity = "0";
    el.style.transform = "translateY(6px)";
    setTimeout(() => el.remove(), 220);
  };

  if (!opts.sticky) setTimeout(dismiss, kind === "error" ? 6000 : 3200);

  return { el, dismiss, update: (t) => { label.textContent = t; } };
}

/* --------------------------------------------------------------- dom helpers */

/**
 * First selector that resolves, falling back to the built-in default.
 *
 * The popup lets you override selectors (selectorComposer and friends); a blank
 * override means "use the default". Returns the winning selector string so the
 * caller can hand it to querySelector.
 */
function pick(override, fallback) {
  const custom = String(override || "").trim();
  if (!custom) return fallback;
  for (const sel of custom.split(/[\n,]+/).map((s) => s.trim()).filter(Boolean)) {
    try {
      if (document.querySelector(sel)) return sel;
    } catch {
      /* invalid selector — try the next one */
    }
  }
  return fallback;
}

/**
 * First element in `list` that is actually rendered.
 *
 * muse.ai ships TWO textarea[aria-label="Message"] nodes: a 0x0 prehydration
 * stub that stays in the DOM, and the real composer. querySelector returns the
 * stub, so every reply was typed into an invisible element, the real composer
 * stayed empty, and the Send button (which only mounts once the real composer
 * has text) never appeared. Nothing ran and nothing complained.
 */
function firstVisible(list) {
  for (const el of list) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0 && el.offsetParent !== null) return el;
  }
  return null;
}

function queryAll(selector, fallback) {
  try {
    return [...document.querySelectorAll(selector)];
  } catch {
    return [...document.querySelectorAll(fallback)];
  }
}

function composer() {
  const sel = pick(settings?.selectorComposer, SEL.composer);
  return firstVisible(queryAll(sel, SEL.composer)) || document.querySelector(sel);
}

function isStreaming() {
  return Boolean(document.querySelector(SEL.stop));
}

function latestAssistantMessage() {
  const log = document.querySelector(pick(settings?.selectorMessage, SEL.log));
  if (!log) return null;
  const list = [...log.children];
  for (let i = list.length - 1; i >= 0; i--) {
    const row = list[i];
    if (row.querySelector(SEL.userBubble)) continue;
    if (!row.innerText || !row.innerText.trim()) continue;
    return row;
  }
  return null;
}

const BLOCK_TAGS = new Set([
  "p", "div", "li", "ul", "ol", "pre", "blockquote", "tr",
  "h1", "h2", "h3", "h4", "h5", "h6", "table", "section", "article",
]);

/**
 * Rebuild the message text from the DOM, faithfully.
 *
 * innerText was destroying file bodies two ways:
 *   1. It collapses whitespace, and deleting <pre> threw away any body that
 *      markdown had rendered as a code block — leaving an empty tag.
 *   2. Indentation came back as U+00A0 (non-breaking space), so the file got
 *      written with NBSPs instead of spaces.
 *
 * This walks the tree instead: block elements and <br> become newlines, <pre>
 * keeps its literal text, and NBSP is normalised to a real space. It also
 * records which ranges came from <pre>/<code>, so a tag that merely QUOTES the
 * syntax can be told apart from one that is being requested.
 */
function renderText(root) {
  const codeRanges = [];
  let out = "";

  const walk = (node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      out += node.nodeValue.replace(/\u00a0/g, " ");
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    if (node.classList && node.classList.contains("sr-only")) return;

    const tag = node.tagName.toLowerCase();
    if (tag === "br") {
      out += "\n";
      return;
    }

    const isBlock = BLOCK_TAGS.has(tag);
    const isCode = tag === "pre" || tag === "code" || tag === "kbd" || tag === "samp";
    const start = out.length;

    if (isBlock && out && !out.endsWith("\n")) out += "\n";
    for (const child of node.childNodes) walk(child);
    if (isBlock && out && !out.endsWith("\n")) out += "\n";

    if (isCode) codeRanges.push([start, out.length]);
  };

  walk(root);
  return { text: out, codeRanges };
}

/* ------------------------------------------------------------- text insertion */

function insertText(el, text) {
  el.focus();

  if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
    const proto =
      el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
    if (setter) setter.call(el, text);
    else el.value = text;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return el.value === text;
  }

  const sel = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(el);
  sel.removeAllRanges();
  sel.addRange(range);
  document.execCommand("delete", false);

  const html = text
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/\n/g, "<br>");
  document.execCommand("insertHTML", false, html);
  el.dispatchEvent(new InputEvent("input", { bubbles: true, data: text }));
  return (el.innerText || "").includes(text.split("\n")[0].slice(0, 20));
}

async function submit(el) {
  // Send button mounts only once the composer is non-empty.
  for (let i = 0; i < 15; i++) {
    const btn = document.querySelector(pick(settings?.selectorSendButton, SEL.send));
    if (btn && !btn.disabled) {
      btn.click();
      await sleep(250);
      if (!composer()?.value) return true;
    }
    await sleep(80);
  }

  el.focus();
  for (const type of ["keydown", "keypress", "keyup"]) {
    el.dispatchEvent(
      new KeyboardEvent(type, {
        key: "Enter",
        code: "Enter",
        keyCode: 13,
        which: 13,
        bubbles: true,
        cancelable: true,
      })
    );
  }
  await sleep(300);
  return !composer()?.value;
}

/* ----------------------------------------------------------------- formatting */

function formatReply(tagText, res) {
  // tagText is a string for one tag, or an array of tag strings for a
  // multi-tag message. The label stays short: one tag shows its first line,
  // several show the count plus the first tag's first line.
  const tags = Array.isArray(tagText) ? tagText : [tagText];
  const first = tags[0].trim().split("\n")[0].slice(0, 90);
  const label = tags.length > 1 ? `${tags.length} tags: ${first}` : first;

  if (!res?.ok) {
    // /tag reports failures inside `output`, and only sets `error` for transport
    // problems. Showing "unknown error" when output held the real reason made a
    // lost markdown divider look like a mystery bug.
    const detail = res?.error || (res?.output || "").trim() || "no detail returned";
    return [
      "```text",
      "<tool_result>",
      `tag: ${label}`,
      `status: failed`,
      detail,
      "</tool_result>",
      "```",
    ].join("\n");
  }

  return [
    "```text",
    `<tool_result count="${res.count ?? 1}" in="${res.duration_ms ?? "?"}ms">`,
    (res.output || "(no output)").trimEnd(),
    "</tool_result>",
    "```",
  ].join("\n");
}

/* ---------------------------------------------------------------- tag extraction */

/**
 * Pull every supported tag out of a message, in order, including each body
 * and closing tag. Self-closing tags end at `>`. Returns [] when there is
 * none. Tags inside a code span / fence (codeRanges) are being shown, not
 * run, so they are skipped — same rule as before, just for all tags now.
 */
function extractTagBlocks(text, codeRanges = []) {
  const names =
    "view_file|list_dir|create_file|edit_file|insert_file|execute_command|execute_bg|check_job|kill_job";
  const inCode = (pos) => codeRanges.some(([s, e]) => pos >= s && pos < e);
  const found = []; // [position, tagText], sorted by position at the end

  const paired = new RegExp(`<(${names})\\b[^>]*>[\\s\\S]*?</\\1\\s*>`, "gi");
  let m;
  while ((m = paired.exec(text)) !== null) {
    if (!inCode(m.index)) found.push([m.index, m[0]]);
  }
  // Self-closing tags that were not already covered by a paired match.
  const selfClosing = new RegExp(`<(?:${names})\\b[^>]*/>`, "gi");
  while ((m = selfClosing.exec(text)) !== null) {
    if (inCode(m.index)) continue;
    if (found.some(([, f]) => f.includes(m[0]))) continue;
    found.push([m.index, m[0]]);
  }
  found.sort((a, b) => a[0] - b[0]);
  return found.map(([, tag]) => tag);
}

// Back-compat name: the old single-tag callers used this.
function extractTagBlock(text, codeRanges = []) {
  return extractTagBlocks(text, codeRanges)[0] ?? null;
}

const TAG_NAMES = new Set([
  "view_file", "list_dir", "create_file", "edit_file", "insert_file",
  "execute_command", "execute_bg", "check_job", "kill_job",
]);

// Sentinel on the first line inside a fence. Belt and braces: it survives even
// when a renderer drops the fence language, and it makes intent explicit.
const FENCE_SENTINEL = "@@watcher";

// muse.ai puts the fence language on an ANCESTOR of <pre>, not on <pre> or
// <code> (measured live: <div class="ur-sm-code" data-lang="watcher"><pre ...>).
// Looking only at pre/code is what made it look stripped at first.
const FENCE_LANG_ATTR = "data-lang";

function fenceLanguage(pre) {
  const holder = pre.closest(`[${FENCE_LANG_ATTR}]`);
  return (holder?.getAttribute(FENCE_LANG_ATTR) || "").trim().toLowerCase();
}

/**
 * Pull every tag out of fenced code blocks, in document order.
 *
 * This is the byte-exact path. Verified live on muse.ai: a bare tag loses every
 * leading space, because the markdown step parses it as HTML and swallows the
 * indentation before it ever reaches the DOM (the <p> arrives with the spaces
 * already gone — textContent cannot recover what the parser dropped). Inside a
 * fence the same tag keeps 4/8/12-space indentation and its exact newlines.
 *
 * A fence counts as a request when it is tagged `watcher` OR its first non-empty
 * line is the sentinel. Anything else — plain fences, ```xml, ```text — is a
 * quoted example and stays inert, which is what keeps documentation safe.
 * Returns [] when no watcher fence holds a tag.
 */
function extractTagFenced(root) {
  const blocks = [];
  for (const pre of root.querySelectorAll("pre")) {
    const text = pre.textContent || "";
    if (!TAG_RE.test(text)) continue;

    const lines = text.split("\n");
    const first = lines.findIndex((l) => l.trim());
    if (first < 0) continue;

    const sentinel = lines[first].trim().toLowerCase() === FENCE_SENTINEL;
    if (!sentinel && fenceLanguage(pre) !== "watcher") continue;

    const body = lines.slice(sentinel ? first + 1 : 0).join("\n");
    blocks.push(...extractTagBlocks(body));
  }
  return blocks;
}

/**
 * Rebuild every tag from real DOM elements, if the page parsed them.
 *
 * When a renderer passes markup through, <edit_file path="..."> becomes an
 * actual element: the attribute survives on the node and its body survives as
 * textContent, untouched by markdown. That is the ONLY lossless source — the
 * flattened text has already had "=======" treated as a heading underline and
 * ">>>>>>>" as a blockquote by then.
 *
 * Returns [] when no tag was parsed as an element (some sanitizers strip
 * unknown tags, in which case the text path still applies).
 */
function extractTagElement(root) {
  const blocks = [];
  for (const el of root.querySelectorAll("*")) {
    const name = el.tagName.toLowerCase();
    if (!TAG_NAMES.has(name)) continue;
    if (el.closest("pre, code")) continue; // quoted example

    const attrs = [...el.attributes]
      .map((a) => `${a.name}="${a.value.replace(/"/g, "&quot;")}"`)
      .join(" ");

    // textContent, not innerText: it keeps newlines and indentation verbatim.
    const body = el.textContent || "";
    const open = `<${name}${attrs ? " " + attrs : ""}>`;

    if (!body.trim()) {
      blocks.push(attrs ? `<${name} ${attrs}/>` : `<${name}/>`);
    } else {
      blocks.push(`${open}${body}</${name}>`);
    }
  }
  return blocks;
}

/* ---------------------------------------------------------------- in-page ask */

/** Themed replacement for window.confirm — Enter runs, Escape skips. */
function ask(command) {
  return new Promise((resolve) => {
    const wrap = document.createElement("div");
    wrap.style.cssText =
      "position:fixed;inset:0;z-index:2147483647;display:flex;align-items:center;" +
      "justify-content:center;background:rgba(6,8,12,.62);backdrop-filter:blur(3px);" +
      "font:13px/1.5 ui-sans-serif,system-ui,sans-serif";

    const card = document.createElement("div");
    card.style.cssText =
      "width:min(520px,90vw);background:#15151f;color:#e8e8f0;" +
      "border:1px solid #2b2b3a;border-radius:14px;padding:16px 18px;" +
      "box-shadow:0 24px 70px rgba(0,0,0,.6)";

    const title = document.createElement("div");
    title.textContent = "Run this command?";
    title.style.cssText = "font-weight:700;font-size:14px;margin-bottom:10px";

    const pre = document.createElement("pre");
    pre.textContent = command;
    pre.style.cssText =
      "margin:0 0 14px;padding:10px 12px;background:#0c0c13;border:1px solid #262636;" +
      "border-radius:9px;font:12px/1.5 ui-monospace,monospace;white-space:pre-wrap;" +
      "word-break:break-word;max-height:37vh;overflow:auto";

    const row = document.createElement("div");
    row.style.cssText = "display:flex;gap:8px;justify-content:flex-end";

    const mkBtn = (text, primary) => {
      const b = document.createElement("button");
      b.textContent = text;
      b.style.cssText =
        "padding:7px 14px;border-radius:8px;cursor:pointer;font:inherit;" +
        (primary
          ? "background:#5cc8ff;color:#06121b;border:1px solid #5cc8ff;font-weight:600"
          : "background:#202030;color:#e8e8f0;border:1px solid #2b2b3a");
      return b;
    };

    const deny = mkBtn("Skip", false);
    const allow = mkBtn("Run", true);

    const done = (v) => {
      wrap.remove();
      document.removeEventListener("keydown", onKey, true);
      resolve(v);
    };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); done(false); }
      if (e.key === "Enter") { e.preventDefault(); done(true); }
    };

    deny.addEventListener("click", () => done(false));
    allow.addEventListener("click", () => done(true));
    wrap.addEventListener("click", (e) => { if (e.target === wrap) done(false); });
    document.addEventListener("keydown", onKey, true);

    row.append(deny, allow);
    card.append(title, pre, row);
    wrap.appendChild(card);
    document.documentElement.appendChild(wrap);
    allow.focus();
  });
}

/* ------------------------------------------------------------------ execution */

async function handleTag(tagText, el) {
  // Single-tag entry point, kept for compat. Multi-tag goes via handleTags.
  return handleTags(Array.isArray(tagText) ? tagText : [tagText], el);
}

async function handleTags(tagTexts, el) {
  const tags = (tagTexts || []).map((t) => String(t).trim()).filter(Boolean);
  el.setAttribute(HANDLED_ATTR, "1");
  if (!tags.length) return;
  // One payload for all tags, in order. The server runs them sequentially
  // and stops on the first error, returning all results together — so
  // dry/ask only need to happen once, for the whole message, not per tag.
  const cmd = tags.join("\n");

  if (settings.mode === "dry") {
    toast(
      `Dry run — would run ${tags.length} tag(s):\n${cmd.slice(0, 400)}`,
      "info",
    );
    return;
  }

  if (settings.mode === "ask") {
    const ok = await ask(cmd);
    if (!ok) {
      toast("Watcher: skipped", "info");
      return;
    }
  }

  const pill = toast(
    tags.length > 1
      ? `Running ${tags.length} tags: ${tags[0].split("\n")[0].slice(0, 70)}`
      : `Running: ${cmd.split("\n")[0].slice(0, 70)}`,
    "run",
    {
    sticky: true,
    action: "Cancel",
    onAction: () => {
      cancelled = true;
      toast("Watcher: cancelled", "info");
    },
  });

  // Don't fight the composer while a reply is still generating.
  for (let i = 0; i < 150 && isStreaming(); i++) await sleep(200);

  if (cancelled) {
    pill?.dismiss();
    return;
  }

  const res = await send({ type: "watcher:tag", payload: { tag: cmd } });
  pill?.dismiss();
  if (cancelled) return;

  const reply = formatReply(tags, res);

  const box = composer();
  if (!box) {
    toast("Watcher: composer not found", "error");
    return;
  }

  if (!settings.autoSend) {
    insertText(box, reply);
    toast("Watcher: output inserted — review and send", "info");
    return;
  }

  insertText(box, reply);
  await sleep(150);
  const sent = await submit(box);
  toast(sent ? "Watcher: output sent" : "Watcher: send failed", sent ? "ok" : "error");
}

async function tick() {
  if (busy || !settings?.enabled) return;
  if (isStreaming()) return;

  const el = latestAssistantMessage();
  if (!el) return;
  if (el.getAttribute(HANDLED_ATTR) === "1") return;

  // Prefer the parsed element: a page that passes markup through gives us the
  // real attribute and an untouched textContent body, which is the only place
  // "=======" and ">>>>>>>" survive markdown rendering. Fall back to the
  // flattened text when the tag was stripped rather than parsed.
  // Order matters. A sentinel fence is the byte-exact source and must win:
  // muse.ai mangles bare tags before they reach the DOM, so anything read from
  // flattened text is a lossy fallback, never a preference.
  const { text: rendered, codeRanges } = renderText(el);
  // Each extractor now returns ALL tags it finds, in order. Priority is
  // unchanged: fenced first (byte-exact), then parsed elements, then
  // flattened text. Only the first non-empty source is used, so the same
  // tags are never run twice from two different readings.
  const fenced = extractTagFenced(el);
  const blocks = fenced.length
    ? fenced
    : (() => {
        const els = extractTagElement(el);
        return els.length ? els : extractTagBlocks(rendered, codeRanges);
      })();
  if (!blocks.length) return;

  // Focus-gating: leave it unhandled so it runs when the tab is next focused.
  if (settings.requireFocus && !document.hasFocus()) return;

  busy = true;
  cancelled = false;
  try {
    await handleTags(blocks, el);
  } catch (err) {
    console.error("[watcher]", err);
    toast(`Watcher error: ${err?.message || err}`, "error");
  } finally {
    busy = false;
  }
}

/* ------------------------------------------------------------------- lifecycle */

function schedule() {
  clearTimeout(debounceTimer);
  debounceTimer = setTimeout(tick, 600);
}

function reportStatus() {
  return {
    ok: true,
    host: location.hostname,
    enabled: Boolean(settings?.enabled),
    mode: settings?.mode || "auto",
    busy,
    streaming: isStreaming(),
    hasComposer: Boolean(composer()),
    handled: document.querySelectorAll(`[${HANDLED_ATTR}="1"]`).length,
    ledger: settings?.replayOnReload ? "off" : "on",
  };
}

async function init() {
  // Register the observer and the message listener FIRST, before touching
  // settings. The old code awaited loadSettings() and returned when it failed,
  // which meant a cold start (background page not yet awake -> sendMessage
  // rejects) left the tab with NO observer and NO listener, permanently. That is
  // why the extension looked dead until the toolbar icon woke the background.
  let historyStamped = false;

  const stampHistory = () => {
    if (historyStamped || !settings) return;
    historyStamped = true;
    if (settings.replayOnReload) return;
    const candidates = document.querySelectorAll(`[role="log"] > *`);
    const last = candidates[candidates.length - 1];
    const pending = last && latestAssistantMessage() === last ? last : null;
    candidates.forEach((n) => {
      if (n !== pending) n.setAttribute(HANDLED_ATTR, "1");
    });
  };

  try {
    api.runtime.onMessage.addListener((msg, _sender, respond) => {
      if (msg?.type === "watcher:status") {
        respond(reportStatus());
        return true;
      }
      if (msg?.type === "watcher:rescan") {
        document.querySelectorAll(`[${HANDLED_ATTR}]`).forEach((n) => n.removeAttribute(HANDLED_ATTR));
        historyStamped = true;
        tick();
        respond({ ok: true });
        return true;
      }
      if (msg?.type === "watcher:cancel") {
        cancelled = true;
        respond({ ok: true });
        return true;
      }
      if (msg?.type === "watcher:settingsChanged") {
        loadSettings().then(() => toast("Watcher: settings reloaded", "info"));
        respond({ ok: true });
        return true;
      }
      return false;
    });
  } catch (e) {
    console.warn("[watcher] could not register listener:", e?.message || e);
  }

  // The observer is harmless before settings arrive: tick() returns early while
  // settings is null, and the first successful load runs tick() directly.
  observer = new MutationObserver(schedule);
  observer.observe(document.body, { childList: true, subtree: true, characterData: true });
  window.addEventListener("focus", schedule);

  const loaded = await loadSettingsWithRetry();
  if (!loaded) {
    // Do NOT give up. The listener and observer are already live, but neither
    // will do anything useful while settings is null, so schedule a slow retry
    // that keeps trying for as long as the tab lives. Clicking the toolbar icon
    // is then unnecessary: the script heals itself.
    console.warn("[watcher] settings unavailable at startup — retrying in background");
    const heal = async () => {
      const s = await loadSettings();
      if (!s) {
        setTimeout(heal, 5000);
        return;
      }
      if (!/(^|\.)muse\.ai$/.test(location.hostname) && !settings.allowAnyHost) return;
      stampHistory();
      tick();
    };
    setTimeout(heal, 2000);
    return;
  }

  if (!/(^|\.)muse\.ai$/.test(location.hostname) && !settings.allowAnyHost) return;

  stampHistory();
  if (settings.debug) console.log("[watcher] active on", location.hostname);
  tick();
}

init();
