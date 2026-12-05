#!/usr/bin/env python3
"""End-to-end test: real content.js, real local server, Helium (headed).

    python3 test/run_test.py
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import uuid
import sys

from playwright.sync_api import sync_playwright

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = ROOT / "test" / "mock-chat.html"
TOKEN = (ROOT / ".watcher_token").read_text().strip()
HELIUM = "/usr/bin/helium-browser"

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def wait_for_replies(page, n: int, timeout: int = 20000) -> None:
    page.wait_for_function(f"() => (window.__sent || []).length >= {n}", timeout=timeout)


def main() -> int:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=HELIUM, headless=False)
        page = browser.new_page(viewport={"width": 1200, "height": 820})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"http://127.0.0.1:8766/test/mock-chat.html?standalone=1&token={TOKEN}")
        page.wait_for_timeout(500)

        # --- 1: happy path -------------------------------------------------
        page.evaluate(
            """() => window.addMessage(
                "assistant",
                "let me look.\\n\\n<execute_command>echo watcher-e2e-ok; whoami</execute_command>"
            )"""
        )
        wait_for_replies(page, 1)
        page.wait_for_timeout(400)

        sent = page.evaluate("() => window.__sent")
        reply = sent[0] if sent else ""
        check("exactly one reply sent", len(sent) == 1, f"sent={len(sent)}")
        check("reply is a fenced block", reply.startswith("```text") and reply.rstrip().endswith("```"))
        check("reply has tool_result", "<tool_result" in reply)
        check("reply wraps command_result", "<command_result>" in reply)
        check("exit_code 0 reported", "exit_code: 0" in reply)
        check("real stdout captured", "watcher-e2e-ok" in reply)
        check("no spurious stderr", "stderr:" not in reply)
        check("composer cleared after send", page.evaluate("() => document.getElementById('msg').value === ''"))
        check("newlines survived insertion", reply.count("\n") >= 5, f"lines={reply.count(chr(10))}")

        # --- 2: non-zero exit ----------------------------------------------
        # Unique command text: identical messages are deduped by design.
        page.evaluate(
            """() => window.addMessage(
                "assistant",
                "second <execute_command>echo two; exit 7</execute_command>"
            )"""
        )
        wait_for_replies(page, 2)
        page.wait_for_timeout(300)
        sent2 = page.evaluate("() => window.__sent")
        check("second reply sent", len(sent2) == 2, f"sent={len(sent2)}")
        check("non-zero exit reported", "exit_code: 7" in sent2[-1])

        # --- 3: stderr captured --------------------------------------------
        page.evaluate(
            """() => window.addMessage(
                "assistant",
                "third <execute_command>echo oops >&2; echo fine</execute_command>"
            )"""
        )
        wait_for_replies(page, 3)
        page.wait_for_timeout(300)
        sent3 = page.evaluate("() => window.__sent")
        check("stderr section rendered", "stderr:" in sent3[-1] and "oops" in sent3[-1])
        check("stdout still captured alongside stderr", "fine" in sent3[-1])

        # --- 3b: a verbatim repeat MUST run ---------------------------------
        # Muse retries with identical text ("trying again on the same file").
        # Hashing message text used to swallow those retries silently, so this
        # now asserts the opposite: same text, new message, it runs again.
        before_dup = len(page.evaluate("() => window.__sent"))
        page.evaluate(
            """() => window.addMessage(
                "assistant",
                "third <execute_command>echo oops >&2; echo fine</execute_command>"
            )"""
        )
        wait_for_replies(page, before_dup + 1)
        page.wait_for_timeout(300)
        check(
            "verbatim repeat runs again",
            len(page.evaluate("() => window.__sent")) == before_dup + 1,
            f"{before_dup} -> {len(page.evaluate('() => window.__sent'))}",
        )

        # --- 4: no duplicate execution on re-render -------------------------
        before = len(page.evaluate("() => window.__sent"))
        page.evaluate("() => document.getElementById('log').dispatchEvent(new Event('x'))")
        page.wait_for_timeout(1500)
        after = len(page.evaluate("() => window.__sent"))
        check("no duplicate execution", after == before, f"{before} -> {after}")

        # --- 5: user message is never scanned -------------------------------
        page.evaluate("""() => window.addMessage("user", "<execute_command>echo should-not-run</execute_command>")""")
        page.wait_for_timeout(1500)
        sent5 = page.evaluate("() => window.__sent")
        check("user messages ignored", not any("should-not-run" in s for s in sent5))

        # --- 6: a normal assistant message does nothing ---------------------
        page.evaluate("""() => window.addMessage("assistant", "just chatting, no tags here")""")
        page.wait_for_timeout(1200)
        check("plain message ignored", len(page.evaluate("() => window.__sent")) == len(sent5))

        # --- 7: a tag inside a code block is an example, not a request ------
        before7 = len(page.evaluate("() => window.__sent"))
        page.evaluate(
            """() => window.addMessage(
                "assistant",
                "Example syntax:\\n\\n```xml\\n<execute_command>echo QUOTED-EXAMPLE</execute_command>\\n```\\n\\nThat is how."
            )"""
        )
        page.wait_for_timeout(2500)
        after7 = page.evaluate("() => window.__sent")
        check("fenced example not executed", len(after7) == before7, f"{before7} -> {len(after7)}")

        # --- 8: file tags work through the same path -----------------------
        sample = ROOT / "test" / "sample-tag.txt"
        sample.write_text("alpha\nbeta\ngamma\n")
        page.evaluate(
            """(p) => window.addMessage(
                "assistant",
                "reading " + p + " <view_file path='" + p + "'/>"
            )""",
            str(sample),
        )
        wait_for_replies(page, before7 + 1)
        page.wait_for_timeout(400)
        sent8 = page.evaluate("() => window.__sent")
        last8 = sent8[-1] if sent8 else ""
        check("view_file tag returned content", "alpha" in last8 and "gamma" in last8)
        check("view_file tag stays fenced", last8.startswith("```text"))

        # --- 9: file bodies keep indentation (regression: innerText) --------
        body = 'def greet(name):\n    if name:\n        return "hi"\n    return "no"'
        for shape, marker in (("pre", "ws_pre"), ("br", "ws_br")):
            target = pathlib.Path(tempfile.gettempdir()) / f"{marker}_{uuid.uuid4().hex[:6]}.py"
            page.evaluate(
                """([body, path, shape]) => {
                  const row = document.createElement('div');
                  row.className = 'assistant';
                  const sr = document.createElement('span');
                  sr.className = 'sr-only'; sr.textContent = 'Assistant message: ';
                  row.appendChild(sr);
                  const bubble = document.createElement('div');
                  bubble.className = 'bubble';
                  if (shape === 'pre') {
                    bubble.innerHTML = '<p>&lt;create_file path="' + path + '"&gt;</p><pre><code></code></pre><p>&lt;/create_file&gt;</p>';
                    bubble.querySelector('code').textContent = body;
                  } else {
                    // fromCharCode avoids every escaping layer between here and JS.
                    const lines = body
                      .split(String.fromCharCode(10))
                      .map((l) => l.replace(/ /g, String.fromCharCode(160)))
                      .join('<br>');
                    bubble.innerHTML = '<p>&lt;create_file path="' + path + '"&gt;<br>' + lines + '<br>&lt;/create_file&gt;</p>';
                  }
                  row.appendChild(bubble);
                  document.getElementById('log').appendChild(row);
                }""",
                [body, str(target), shape],
            )
            page.wait_for_timeout(3500)
            exists = target.exists()
            written = target.read_text() if exists else ""
            check(f"{shape}-rendered body creates file", exists, str(target))
            check(f"{shape} body keeps indentation", written.strip() == body, repr(written[:50]))
            check(f"{shape} body has no NBSP", "\u00a0" not in written)
            target.unlink(missing_ok=True)

        # --- 10: reload behavior -------------------------------------------
        # The log is already rendered when content.js initializes, exactly like
        # a reload. A trailing unanswered tag must still run; a tag with a
        # reply after it is history and must not.
        seed_page = browser.new_page(viewport={"width": 1200, "height": 820})
        seed_page.goto(f"http://127.0.0.1:8766/test/mock-chat.html?standalone=1&token={TOKEN}&seed=pending")
        try:
            wait_for_replies(seed_page, 1, timeout=15000)
            check("pending tag runs after reload", True)
        except Exception:
            check("pending tag runs after reload", False, "never sent a reply")
        seed_page.close()

        history_page = browser.new_page(viewport={"width": 1200, "height": 820})
        history_page.goto(f"http://127.0.0.1:8766/test/mock-chat.html?standalone=1&token={TOKEN}&seed=answered")
        history_page.wait_for_timeout(4000)
        ran_history = history_page.evaluate("() => (window.__sent || []).length")
        check("answered tag not replayed after reload", ran_history == 0, f"sent={ran_history}")
        history_page.close()

        check("no uncaught page errors", not errors, "; ".join(errors[:2]))

        page.screenshot(path=str(ROOT / "test" / "mock-chat.png"), full_page=True)
        browser.close()

    failed = [c for c in CHECKS if not c[1]]
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    print(json.dumps({"screenshot": str(ROOT / "test" / "mock-chat.png")}))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
