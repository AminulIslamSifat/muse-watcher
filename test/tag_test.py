#!/usr/bin/env python3
"""Tag protocol tests — parsing edge cases and the safety guards.

    python3 test/tag_test.py
"""

from __future__ import annotations

import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tagparse  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def tags(text: str) -> list[str]:
    return [t[2] for t in tagparse.find_tags(text)]


def main() -> int:
    # --- detection -------------------------------------------------------
    check("finds a paired tag", len(tags("<execute_command>ls</execute_command>")) == 1)
    check("finds a self-closing tag", len(tags('<view_file path="/x"/>')) == 1)
    check("finds self-closing without slash", len(tags('<view_file path="/x">')) == 1)
    check("finds multiple tags", len(tags('<view_file path="/a"/><execute_bg>sleep 1</execute_bg>')) == 2)
    check("prose-only finds nothing", tags("just talking, no tags") == [])

    # --- the code-block guard (this is the one that matters) --------------
    fenced = "Example:\n\n```xml\n<execute_command>echo NO</execute_command>\n```\n\ndone"
    check("tag inside a fence is ignored", tags(fenced) == [])
    inline = "Use `<execute_command>echo NO</execute_command>` like that."
    check("tag inside inline code is ignored", tags(inline) == [])
    mixed = fenced + "\n\nreal: <execute_command>echo YES</execute_command>"
    found = tags(mixed)
    check("real tag survives next to a fenced one",
          len(found) == 1 and "YES" in found[0], f"found={len(found)}")

    # --- attribute parsing ------------------------------------------------
    a = tagparse.parse_attrs('<view_file path="/x/y.py" start="2" end="9"/>')
    check("double-quoted attrs", a.get("path") == "/x/y.py" and a.get("start") == "2")
    b = tagparse.parse_attrs("<view_file path='/x/y.py'/>")
    check("single-quoted attrs", b.get("path") == "/x/y.py")
    c = tagparse.parse_attrs('<view_file path = "/x" full="true" />')
    check("spaces around =", c.get("path") == "/x" and c.get("full") == "true")
    d = tagparse.parse_attrs('<view_file path="/tmp/a>b.txt"/>')
    check("'>' inside attr value", d.get("path") == "/tmp/a>b.txt", str(d))
    e = parse = tagparse.parse_attrs('<x a="1" a="2"/>')
    check("first attr wins on duplicates", e.get("a") == "1", str(e))

    # --- SEARCH/REPLACE block parsing -------------------------------------
    body = "\n<<<<<<< SEARCH\nold line\n=======\nnew line\n>>>>>>> REPLACE\n"
    blocks = tagparse.parse_blocks(body)
    check("parses one block", len(blocks) == 1, str(len(blocks)))
    check("old_str correct", blocks[0]["old_str"] == "old line", repr(blocks[0]["old_str"]))
    check("new_str correct", blocks[0]["new_str"] == "new line", repr(blocks[0]["new_str"]))

    two = (
        "\n<<<<<<< SEARCH\na\n=======\nA\n>>>>>>> REPLACE\n"
        "<<<<<<< SEARCH\nb\n=======\nB\n>>>>>>> REPLACE\n"
    )
    check("parses two blocks", len(tagparse.parse_blocks(two)) == 2)

    try:
        tagparse.parse_blocks("\n<<<<<<< SEARCH\nunclosed\n")
        check("unterminated block raises", False)
    except Exception as exc:
        check("unterminated block raises", "unterminated" in str(exc).lower(), str(exc)[:50])

    # --- body dedent ------------------------------------------------------
    body = "\n    line one\n    line two\n"
    check("dedents tag body", tagparse._dedent_body(body) == "line one\nline two")

    # --- dispatch errors are returned, never raised -----------------------
    out = tagparse.run_tag("<view_file path='/definitely/not/here.txt'/>")
    check("missing file returns error text", out.startswith("error:"), out[:40])

    probe = pathlib.Path(tempfile.gettempdir()) / "tagtest_create_probe.py"
    probe.unlink(missing_ok=True)
    out = tagparse.run_tag(f'<create_file path="{probe}">x</create_file>')
    check("create_file works", out.startswith("Created"), out[:40])
    out = tagparse.run_tag(f'<create_file path="{probe}">x</create_file>')
    check("create_file refuses overwrite", out.startswith("error:") and "already exists" in out, out[:60])
    probe.unlink(missing_ok=True)

    # --- classic markers must still parse (used by the DOM-element path) ----
    body = "\n".join([
        "<" * 7 + " SEARCH",
        "line one",
        "line two",
        "=" * 7,
        "line one",
        "CHANGED",
        ">" * 7 + " REPLACE",
    ])
    blocks = tagparse.parse_blocks(body)
    check("classic ======= divider parses", len(blocks) == 1, f"{len(blocks)} blocks")
    if blocks:
        check("classic old_str intact", blocks[0]["old_str"] == "line one\nline two", repr(blocks[0]["old_str"]))
        check("classic new_str intact", blocks[0]["new_str"] == "line one\nCHANGED", repr(blocks[0]["new_str"]))

    # --- @@@ marker spellings -------------------------------------------
    for mid in ("@@@ NEW", "@@@ REPLACE", "@@@ DIVIDER"):
        blocks = tagparse.parse_blocks(f"@@@ SEARCH\nold\n{mid}\nnew\n@@@ END")
        check(f"{mid} accepted", len(blocks) == 1 and blocks[0]["old_str"] == "old",
              repr(blocks[0]) if blocks else "no blocks")

    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "f.txt"
        p.write_text("one\ntwo\nthree\n")
        out = tagparse.run_tag(f'<edit_file path="{p}">\n<<<<<<< SEARCH\ntwo\n=======\nTWO\n>>>>>>> REPLACE\n</edit_file>')
        check("edit_file applies", "Edited" in out and p.read_text().split("\n")[1] == "TWO", out[:40])

        out = tagparse.run_tag(f'<edit_file path="{p}" dry_run="true">\n<<<<<<< SEARCH\none\n=======\nONE\n>>>>>>> REPLACE\n</edit_file>')
        check("dry_run does not write", "DRY RUN" in out and p.read_text().startswith("one"), out[:40])

        out = tagparse.run_tag(f'<insert_file path="{p}" at_line="1">\nzero\n</insert_file>')
        check("insert_file at_line", p.read_text().startswith("zero"), p.read_text()[:20])

        out = tagparse.run_tag(f'<view_file path="{p}"/>')
        check("view_file returns lines", "zero" in out and "three" in out)

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
