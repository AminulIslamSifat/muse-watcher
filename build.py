#!/usr/bin/env python3
"""build.py — emit a Firefox XPI and a Chrome/Chromium ZIP from one source.

The two builds differ only in the manifest:

  firefox  background.scripts (event page) + browser_specific_settings.gecko
  chrome   background.service_worker   + no gecko block

Everything else — content.js, popup, background.js — is byte-identical. The
runtime shim `globalThis.browser ?? globalThis.chrome` already covers both.

    python3 build.py
"""

from __future__ import annotations

import json
import pathlib
import shutil
import sys
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent
SRC = ROOT / "extension"
DIST = ROOT / "dist"
VERSION = json.loads((SRC / "manifest.json").read_text())["version"]

# Never ship these.
SKIP_DIRS = {".editor_tools_backups", "__pycache__"}
SKIP_EXT = {".bak", ".pyc", ".swp"}


def files() -> list[pathlib.Path]:
    out = []
    for p in SRC.rglob("*"):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix in SKIP_EXT:
            continue
        out.append(p)
    return sorted(out)


def firefox_manifest() -> dict:
    return json.loads((SRC / "manifest.json").read_text())


def chrome_manifest() -> dict:
    m = json.loads((SRC / "manifest.json").read_text())
    bg = m.pop("background", {})
    m["background"] = {"service_worker": bg.get("service_worker", "background.js")}
    m.pop("browser_specific_settings", None)

    # Chrome grants declared hosts at install, so the grant path is normally
    # dead code. It stops being dead when the user sets site access to
    # "on click" — then content_scripts do not inject, exactly like Firefox.
    # permissions.request() is only legal for hosts declared optional, so
    # mirror them. Harmless while the hosts are already granted.
    m["optional_host_permissions"] = list(m.get("host_permissions", []))
    return m


def write_zip(path: pathlib.Path, manifest: dict) -> int:
    if path.exists():
        path.unlink()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files():
            rel = f.relative_to(SRC).as_posix()
            if rel == "manifest.json":
                z.writestr(rel, json.dumps(manifest, indent=2) + "\n")
            else:
                z.write(f, rel)
    return path.stat().st_size


def main() -> int:
    DIST.mkdir(exist_ok=True)

    ff = DIST / f"watcher-{VERSION}.xpi"
    cr = DIST / f"watcher-chrome-{VERSION}.zip"
    ff_size = write_zip(ff, firefox_manifest())
    cr_size = write_zip(cr, chrome_manifest())

    # Stable aliases, so the install commands never drift.
    for src, alias in ((ff, DIST / "watcher.xpi"), (cr, DIST / "watcher-chrome.zip")):
        shutil.copy2(src, alias)

    for p in (ff, cr):
        with zipfile.ZipFile(p) as z:
            names = z.namelist()
            man = json.loads(z.read("manifest.json"))
            kind = "service_worker" if "service_worker" in man.get("background", {}) else "scripts"
            print(f"{p.name:28} {p.stat().st_size:>6} B  {len(names)} files  bg={kind}  v{man['version']}")
            bad = [n for n in names if n.startswith(".") or n.endswith(".bak")]
            if bad:
                print("  WARNING stray files:", bad)

    return 0


if __name__ == "__main__":
    sys.exit(main())
