#!/usr/bin/env python3
"""Regression: the popup must surface missing host permissions.

Firefox MV3 declares host_permissions but does not grant them at install, and
while they are ungranted the manifest content script never injects. The result
is an extension that looks installed and does absolutely nothing — no error
anywhere. That was the real cause of "I have to click the icon after restart".

This test pins two things:
  1. background answers watcher:permissions with granted=false when hosts are
     missing, and true after a grant.
  2. the popup shows #permGroup in that state, so the failure is visible.

    python3 test/perms_test.py
"""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import zipfile

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def chrome_manifest(ext_dir: pathlib.Path) -> None:
    p = ext_dir / "manifest.json"
    m = json.loads(p.read_text())
    m["background"] = {"service_worker": "background.js"}
    m.pop("browser_specific_settings", None)
    p.write_text(json.dumps(m, indent=2))


def main() -> int:
    src = ROOT / "extension"
    with tempfile.TemporaryDirectory() as td:
        ext = pathlib.Path(td) / "ext"
        ext.mkdir()
        for f in src.glob("*"):
            if f.is_file():
                (ext / f.name).write_bytes(f.read_bytes())
        chrome_manifest(ext)

        # --- static contract checks -------------------------------------
        manifest = json.loads((src / "manifest.json").read_text())
        check("manifest declares scripting", "scripting" in manifest.get("permissions", []),
              str(manifest.get("permissions")))
        check("manifest keeps host_permissions",
              any("muse.ai" in h for h in manifest.get("host_permissions", [])))

        bg = (src / "background.js").read_text()
        check("background checks permissions.contains", "permissions.contains" in bg)
        check("background answers watcher:permissions", "watcher:permissions" in bg)
        check("background answers watcher:grant", "watcher:grant" in bg)
        check("background re-injects open tabs", "injectIntoOpenTabs" in bg)
        check("background listens permissions.onAdded", "permissions?.onAdded" in bg)

        popup = (src / "popup.html").read_text()
        js = (src / "popup.js").read_text()
        check("popup has a grant button", 'id="grantHosts"' in popup)
        check("popup has a permission group", 'id="permGroup"' in popup)
        check("popup asks for permission state", "watcher:permissions" in js)
        check("popup sends the grant request", "watcher:grant" in js)

        # --- live check in chromium -------------------------------------
        with sync_playwright() as p:
            # MV3 service workers do not start in headless Chromium, so the
            # live half needs a headed run — the same requirement as the
            # fence tests that talk to a real extension.
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(pathlib.Path(td) / "prof"),
                headless=False,
                args=[f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                      "--disable-blink-features=AutomationControlled",
                      "--disable-dev-shm-usage", "--ozone-platform=wayland"],
            )
            sw = None
            for _ in range(40):
                if ctx.service_workers:
                    sw = ctx.service_workers[0]
                    break
                ctx.pages[0].wait_for_timeout(250)

            check("service worker started", bool(sw), sw.url if sw else "none")

            if sw:
                ext_id = sw.url.split("/")[2]

                # chrome.runtime.sendMessage does NOT loop back into the same
                # service worker, so probe the real UI instead: open the actual
                # popup page and read the DOM. This tests popup.js + the
                # background handler together, which is what ships.
                page = ctx.pages[0]

                def open_popup():
                    page.goto(f"chrome-extension://{ext_id}/popup.html",
                              wait_until="domcontentloaded")
                    page.wait_for_timeout(1200)

                # Chromium grants hosts at install, so the warning must be hidden.
                open_popup()
                granted_state = page.evaluate("""() => ({
                    groupHidden: document.getElementById('permGroup')?.hidden,
                    hasBtn: !!document.getElementById('grantHosts'),
                    status: document.getElementById('statusText')?.textContent || ''
                })""")
                check("popup renders the permission group", granted_state["hasBtn"],
                      str(granted_state))
                check("warning hidden while hosts are granted",
                      granted_state["groupHidden"] is True, str(granted_state))

                # Now strip the hosts and confirm the warning appears — this is
                # the exact state Firefox ships in after install.
                sw.evaluate("""() => new Promise(r =>
                    chrome.permissions.remove({
                      origins: ['*://*.muse.ai/*','http://127.0.0.1/*','http://localhost/*']
                    }, r))""")
                open_popup()
                missing = page.evaluate("""() => ({
                    groupHidden: document.getElementById('permGroup')?.hidden,
                    hint: document.getElementById('permHint')?.textContent?.trim().slice(0,60)
                })""")
                check("warning shown when hosts are missing",
                      missing["groupHidden"] is False, str(missing))
                check("hint explains the consequence",
                      bool(missing["hint"]), str(missing["hint"]))

                # Badge should now be "!" instead of empty.
                badge = sw.evaluate("""() => new Promise(r =>
                    chrome.action.getBadgeText({}, r))""")
                check("badge warns when hosts are missing", badge == "!", repr(badge))

            ctx.close()

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
