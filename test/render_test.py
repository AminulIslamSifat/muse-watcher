#!/usr/bin/env python3
"""Regression: a tag rendered as a real DOM element must survive markdown.

The failure this guards against (seen live): muse.ai renders markdown, so
<edit_file path="..."> becomes an actual element and its body goes through the
renderer. "=======" turns into a setext heading underline and ">>>>>>>" into a
blockquote, so reading flattened text loses the markers entirely — the opening
tag disappeared and the edit silently never ran.

Reading the element (attribute + textContent) is lossless. This test proves it
against a real markdown renderer, and checks the flattened-text path fails while
the element path succeeds.

    python3 test/render_test.py
"""

from __future__ import annotations

import pathlib
import sys

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tagparse  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def main() -> int:
    src = (ROOT / "extension" / "content.js").read_text()
    funcs = src[src.index("const BLOCK_TAGS"): src.index("/* ---------------------------------------------------------------- in-page ask */")]
    funcs += "\nwindow.renderText = renderText; window.extractTagElement = extractTagElement;"

    target = pathlib.Path("/tmp/render_test_target.txt")
    target.write_text("line one\nline two\nline three\n")

    msg = f"""file's still the original, so nothing changed.

<edit_file path="{target}">
{"<" * 7} SEARCH
line one
line two
line three
{"=" * 7}
line one
line two - edited by Maria
line three
{">" * 7} REPLACE
</edit_file>"""

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/helium-browser", headless=True)
        page = browser.new_page()
        page.set_content('<div id="out"></div>')
        page.add_script_tag(url="https://cdn.jsdelivr.net/npm/marked@12/marked.min.js")
        page.wait_for_timeout(1500)
        page.add_script_tag(content=funcs)

        got = page.evaluate(
            """(md) => {
              const d = document.getElementById('out');
              d.innerHTML = marked.parse(md);
              return { flat: renderText(d).text, el: extractTagElement(d) };
            }""",
            msg,
        )
        browser.close()

    flat, el = got["flat"], got["el"]

    check("markdown rendered the tag as an element", bool(el), str(el)[:40])
    check("opening tag is absent from flattened text", "<edit_file" not in flat)
    # Divider survival is renderer-dependent: marked keeps it inside a raw-HTML
    # block, while muse.ai turned it into a heading underline (see its DOM).
    # What is universal is that the opening tag is gone, so the flat path finds
    # nothing to run — that is the failure this test pins down.
    check("flattened text yields no runnable tag", not tagparse.find_tags(flat), f"{len(tagparse.find_tags(flat))} tags")

    if el:
        check("element path keeps the divider", ("=" * 7) in el)
        check("element path keeps the end marker", (">" * 7) + " REPLACE" in el)
        tags = tagparse.find_tags(el)
        check("element path yields one tag", len(tags) == 1, f"{len(tags)}")
        if tags:
            out = tagparse.run_tag(tags[0][2])
            check("edit applied", out.startswith("Edited"), out.split("\n")[0][:50])

    got_file = target.read_text()
    check("file contains the edit", "line two - edited by Maria" in got_file, repr(got_file[:40]))
    check("file kept its other lines", got_file.startswith("line one\n") and got_file.endswith("line three\n"))
    target.unlink(missing_ok=True)

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
