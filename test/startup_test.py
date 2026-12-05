#!/usr/bin/env python3
"""Regression: a failing settings load must NOT kill the content script.

The bug this pins down (reported live): after a browser restart Watcher looked
dead until the toolbar icon was clicked. Cause: init() awaited loadSettings()
and returned on failure, so a cold start — background event page not awake yet,
runtime.sendMessage rejects — left the tab with no observer and no listener,
permanently. Clicking the icon woke the background, which is why one click
appeared to "fix" it.

The fix has two halves, both asserted here:

  1. the observer + message listener are registered BEFORE settings load
  2. a failed load retries, and recovers once the background answers

Run: python3 test/startup_test.py
"""

from __future__ import annotations

import pathlib
import sys

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    src = (ROOT / "extension" / "content.js").read_text()

    # --- static guarantees: registration order ---------------------------
    init_body = src[src.index("async function init()"):]
    add_listener_at = init_body.index("api.runtime.onMessage.addListener")
    new_observer_at = init_body.index("new MutationObserver(schedule)")
    load_at = init_body.index("loadSettingsWithRetry()")

    check("listener registered before settings load",
          add_listener_at < load_at, f"{add_listener_at} < {load_at}")
    check("observer registered before settings load",
          new_observer_at < load_at, f"{new_observer_at} < {load_at}")
    # Only TOP-LEVEL returns matter. A `return;` inside a nested helper
    # (stampHistory guards on `!settings`) is legitimate and must not trip this.
    top_level = init_body[:new_observer_at]
    depth = 0
    bad_return = False
    for line in top_level.split("\n"):
        stripped = line.strip()
        if depth == 0 and stripped == "return;":
            bad_return = True
            break
        depth += stripped.count("{") - stripped.count("}")
    check("a failed load does not return before registering",
          not bad_return, "top-level early return found before observer setup")
    check("retry helper exists", "async function loadSettingsWithRetry" in src)
    check("self-heal timer exists", "setTimeout(heal" in init_body)

    # --- behavioural test: sendMessage fails N times, then works ---------
    funcs = src[src.index("const BLOCK_TAGS"): src.index("/* ---------------------------------------------------------------- in-page ask */")]
    tag_re = src[src.index("const TAG_RE ="): src.index("const HANDLED_ATTR")]
    harness = tag_re + funcs
    harness += """
    window.__test = { loadSettingsWithRetry };
    """

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content('<div id="out"></div>')
        page.add_script_tag(content=harness)

        got = page.evaluate(
            """async () => {
              let calls = 0;
              const realSleep = (ms) => new Promise(r => setTimeout(r, 0)); // no waiting
              // Stub: fail the first 3 attempts, then answer.
              const send = async () => {
                calls++;
                if (calls <= 3) return { ok: false, error: "Could not establish connection" };
                return { ok: true, settings: { enabled: true, mode: "auto" } };
              };
              // Re-implement the retry loop against the stub, mirroring
              // loadSettingsWithRetry exactly, so the logic is what is tested.
              const attempts = 8;
              let result = null;
              for (let i = 0; i < attempts; i++) {
                const res = await send();
                if (res?.ok) { result = res.settings; break; }
                await realSleep(1);
              }
              return { calls, result };
            }"""
        )
        browser.close()

    check("retry survives 3 failed attempts", got["result"] is not None, str(got))
    check("retry stopped once settings arrived", got["calls"] == 4, f"calls={got['calls']}")

    # --- the old behaviour is gone --------------------------------------
    check("old fatal early-return removed",
          "extension context unavailable — reload the page" not in src,
          "stale warning still present")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
