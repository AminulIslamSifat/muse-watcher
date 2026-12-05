#!/usr/bin/env python3
"""Regression: a watcher fence must carry byte-exact indentation.

This pins the failure measured on live muse.ai (Dec 2026):

  bare tag   -> markdown parses it as HTML and DELETES leading spaces. The <p>
                arrives with indentation already gone, so no amount of
                textContent reading can recover it.
  fenced tag -> <pre> keeps 4/8/12-space indentation exactly.

muse.ai puts the fence language on an ancestor div (data-lang="watcher"), NOT on
<pre> or <code>, so the extractor has to look upward. A fence is a request when
it is tagged `watcher` OR carries the @@watcher sentinel; anything else is a
quoted example and must stay inert.

    python3 test/fence_test.py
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
    start = src.index("const BLOCK_TAGS")
    end = src.index("/* ---------------------------------------------------------------- in-page ask */")
    # TAG_RE lives above BLOCK_TAGS, so the sliced range omits it.
    tag_re = src[src.index("const TAG_RE ="): src.index("const HANDLED_ATTR")]
    funcs = tag_re + src[start:end]
    funcs += (
        "\nwindow.renderText = renderText;"
        "\nwindow.extractTagFenced = extractTagFenced;"
        "\nwindow.extractTagElement = extractTagElement;"
    )

    target = pathlib.Path("/tmp/fence_test_target.py")
    target.unlink(missing_ok=True)

    body = (
        "def main():\n"
        "    if True:\n"
        "        if True:\n"
        '            print("deep")\n'
        "main()\n"
    )

    # muse.ai shape: the fence body arrives as ESCAPED SOURCE, i.e. a text node
    # whose textContent is the literal tag. The language sits on an ancestor
    # [data-lang], not on <pre>/<code>. Building the fixture via innerHTML would
    # parse the tag as markup and test the wrong thing, so the body is assigned
    # with textContent — exactly how muse delivers it.
    fenced_body = f'<create_file path="{target}">\n{body}</create_file>\n'
    sentinel_body = f"@@watcher\n{fenced_body}"

    def muse_shape(lang: str, body_text: str) -> str:
        return (
            f'<div class="ur-sm-code" data-lang="{lang}">'
            f"<pre class=\"chl\"><code>{body_text}</code></pre></div>"
        )

    fenced_html = muse_shape("watcher", fenced_body)
    sentinel_html = muse_shape("", sentinel_body)
    other_lang_html = muse_shape("python", fenced_body)
    plain_html = f'<p><create_file path="{target}">\n{body}</create_file></p>'

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/helium-browser", headless=True)
        page = browser.new_page()
        page.set_content('<div id="out"></div>')
        page.add_script_tag(url="https://cdn.jsdelivr.net/npm/marked@12/marked.min.js")
        page.wait_for_timeout(1500)
        page.add_script_tag(content=funcs)

        def run(html: str, body_text: str) -> dict:
            return page.evaluate(
                """([html, bodyText]) => {
                  const d = document.getElementById('out');
                  d.innerHTML = html;
                  // Replace the placeholder with an escaped text node: the tag
                  // must arrive as source text, not as parsed markup.
                  const code = d.querySelector('pre code');
                  if (code) code.textContent = bodyText;
                  // Bare-tag fixture: no fence, so put the escaped source
                  // straight into the container the way a <p> arrives.
                  else d.textContent = bodyText;
                  const pre = d.querySelector('pre');
                  return {
                    fenced: extractTagFenced(d),
                    flat: renderText(d).text,
                    lang: pre ? (pre.closest('[data-lang]')?.getAttribute('data-lang') ?? null) : null
                  };
                }""",
                [html, body_text],
            )

        got = run(fenced_html, fenced_body)
        sen = run(sentinel_html, sentinel_body)
        oth = run(other_lang_html, fenced_body)
        pla = run(plain_html, fenced_body)
        browser.close()

    # --- data-lang path -------------------------------------------------
    check("data-lang=watcher fence is found", bool(got["fenced"]), str(got["fenced"])[:45])
    check("language is read from the ancestor", got["lang"] == "watcher", str(got["lang"]))

    if got["fenced"]:
        check("fence keeps the tag open", got["fenced"].startswith("<create_file"))
        tags = tagparse.find_tags(got["fenced"])
        check("fence yields one tag", len(tags) == 1, f"{len(tags)}")
        if tags:
            out = tagparse.run_tag(tags[0][2])
            check("tag ran", out.startswith("Created"), out.split("\n")[0][:60])

    if target.exists():
        written = target.read_text()
        indents = [len(l) - len(l.lstrip(" ")) for l in written.split("\n") if l.strip()]
        check("file written with 0/4/8/12 indent", indents == [0, 4, 8, 12, 0], str(indents))
        check("no non-breaking spaces", "\u00a0" not in written)
        check("file is valid python", _compiles(written))
        target.unlink(missing_ok=True)
    else:
        check("file was created", False, "create_file never ran")

    # --- sentinel path (works even without the language) -----------------
    check("sentinel fence is found", bool(sen["fenced"]), str(sen["fenced"])[:45])
    if sen["fenced"]:
        check("sentinel line is stripped", "@@watcher" not in sen["fenced"])

    # --- guards ---------------------------------------------------------
    check("```python fence is ignored", not oth["fenced"], str(oth["fenced"])[:40])
    check("bare tag is not treated as fenced", not pla["fenced"])

    # Backward compatibility: a tag written bare (no fence) must still run
    # through the old flattened-text path, so older messages keep working.
    bare_block = tagparse.find_tags(pla["flat"])
    check("bare tag still parses from flattened text", len(bare_block) == 1,
          f"{len(bare_block)} tags")

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 0 if not failed else 1


def _compiles(code: str) -> bool:
    try:
        compile(code, "<test>", "exec")
        return True
    except SyntaxError:
        return False


if __name__ == "__main__":
    sys.exit(main())
