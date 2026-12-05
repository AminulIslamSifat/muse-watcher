#!/usr/bin/env python3
"""tagparse.py — parse the simple tag protocol and dispatch it.

Deliberately dumb parser: an LLM writes tags in prose, so tolerance matters
more than strictness. Anything malformed comes back as a readable error
string, never an exception, because the error text is what gets typed back
into the chat.

Supported tags
--------------
<view_file path="/x/y.py" start="1" end="60" full="true"/>
<create_file path="/x/new.py" overwrite="true">...content...</create_file>
<edit_file path="/x/y.py" replace_all="true" dry_run="true">
<<<<<<< SEARCH
old
=======
new
>>>>>>> REPLACE
</edit_file>
<insert_file path="/x/y.py" at_line="12">...lines...</insert_file>
<insert_file path="/x/y.py" after="anchor text">...lines...</insert_file>
<execute_bg timeout="600">long running command</execute_bg>
<execute_command timeout="60">normal command</execute_command>
<check_job id="a1b2c3"/>
<kill_job id="a1b2c3"/>
"""

from __future__ import annotations

import html
import re
import threading
import time
import uuid
from dataclasses import dataclass, field

import filetools

# ---------------------------------------------------------------- tag regexes

# Attributes only: name="value" or name='value' or name=value (unquoted).
_ATTR = r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s/>]+))"""
_ATTR_RE = re.compile(_ATTR)

_FENCE_RE = re.compile(r"^[ \t]*```[^\n`]*\n.*?^[ \t]*```[ \t]*$", re.DOTALL | re.MULTILINE)


def _inside_quoted_code(text: str, pos: int) -> bool:
    """Is `pos` inside code that is being SHOWN rather than requested?

    A tag written inside a fence or an inline code span is an example.
    """
    if any(m.start() <= pos < m.end() for m in _FENCE_RE.finditer(text)):
        return True
    return _FENCE_RE.sub("", text[:pos]).count("`") % 2 == 1

# Self-closing tag. The attribute run is quote-aware on purpose: a '>' inside
# an attribute value ("<view_file path='/tmp/a>b.txt'/>") must not end the tag.
_ATTR_RUN = r"""(?:[^>"']|"[^"]*"|'[^']*')*"""
_SELF_RE = re.compile(
    r"<(?P<name>view_file|check_job|kill_job|list_dir)\b(?P<attrs>" + _ATTR_RUN + r")/?>",
    re.IGNORECASE,
)

# Paired tag: <name attr="v">body</name>
_BODY_RE = re.compile(
    r"<(?P<name>create_file|edit_file|insert_file|execute_command|execute_bg)\b(?P<attrs>"
    + _ATTR_RUN
    + r")>"
    r"(?P<body>.*?)"
    r"</(?P=name)\s*>",
    re.IGNORECASE | re.DOTALL,
)

TAG_NAMES = (
    "view_file", "list_dir", "create_file", "edit_file", "insert_file",
    "execute_command", "execute_bg", "check_job", "kill_job",
)

# Any of the above, in either form, for "is there work here?" checks.
ANY_TAG_RE = re.compile(
    r"<(?:" + "|".join(TAG_NAMES) + r")\b",
    re.IGNORECASE,
)


def parse_attrs(raw: str) -> dict[str, str]:
    """Attributes in order-independent form. First occurrence wins, matching
    Sable's parser — a duplicated attribute is model noise, not a correction."""
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw or ""):
        key = m.group(1).lower()
        if key in out:
            continue
        val = next((g for g in m.groups()[1:] if g is not None), "")
        out[key] = html.unescape(val)
    return out


def _as_bool(val: str | None) -> bool:
    return str(val).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(val: str | None, default: int | None = None) -> int | None:
    if val is None or str(val).strip() == "":
        return default
    try:
        return int(str(val).strip())
    except ValueError:
        return default


def find_tags(text: str) -> list[tuple[int, int, str]]:
    """Every supported tag in document order, as (start, end, raw).

    A tag inside a code fence or an inline code span is being SHOWN, so it is
    skipped. Markers that survive Markdown are used instead of fencing the tag:
    see SEARCH_MARK / DIVIDER_MARK / REPLACE_MARK below.
    """
    hits: list[tuple[int, int, str]] = []
    for rx in (_SELF_RE, _BODY_RE):
        for m in rx.finditer(text):
            if _inside_quoted_code(text, m.start()):
                continue
            hits.append((m.start(), m.end(), m.group(0)))
    hits.sort(key=lambda t: t[0])
    # Drop nested/overlapping hits: an outer paired tag already contains them.
    deduped: list[tuple[int, int, str]] = []
    for start, end, raw in hits:
        if deduped and start < deduped[-1][1]:
            continue
        deduped.append((start, end, raw))
    return deduped


def has_tags(text: str) -> bool:
    return bool(ANY_TAG_RE.search(text or ""))


# ------------------------------------------------------------- block parsing

# Block markers that Markdown cannot reinterpret.
#
# The classic <<<<<<< ======= >>>>>>> set does not survive a rendered chat: a
# line of "=" under text is a setext heading underline, ">" starts a blockquote,
# and a leading "<" opens a raw-HTML block where newlines collapse to spaces.
# muse.ai renders markdown, so those markers were being destroyed before the
# extension could read them. "@@@" has no Markdown meaning, so it passes through
# untouched. The classic markers are still accepted as a fallback for plain-text
# input and for anything already in flight.
# "REPLACE" is accepted as BOTH the divider and the end marker: models write
# SEARCH/NEW/END and SEARCH/REPLACE/END with equal confidence, and the position
# disambiguates them (inside a SEARCH body it opens NEW, inside a NEW body it
# closes). Rejecting one spelling produced a dead end where the error message
# said "SEARCH/REPLACE not found", so the model tried MORE REPLACE spellings.
_SEARCH_MARK = re.compile(r"^\s*(?:@{3,}\s*SEARCH|<{7,}\s*SEARCH)\s*$", re.IGNORECASE)
_DIVIDER_MARK = re.compile(r"^\s*(?:@{3,}\s*(?:NEW|DIVIDER|REPLACE)|={7,})\s*$", re.IGNORECASE)
_REPLACE_MARK = re.compile(r"^\s*(?:@{3,}\s*(?:END|REPLACE)|>{7,}\s*REPLACE)\s*$", re.IGNORECASE)


def parse_blocks(body: str) -> list[dict]:
    """Parse SEARCH/REPLACE blocks inside an <edit_file> body."""
    blocks: list[dict] = []
    state = "outside"
    old: list[str] = []
    new: list[str] = []

    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if state == "outside":
            if _SEARCH_MARK.match(line):
                state, old = "search", []
        elif state == "search":
            if _DIVIDER_MARK.match(line):
                state, new = "replace", []
            else:
                old.append(line)
        else:
            if _REPLACE_MARK.match(line):
                blocks.append({"old_str": "\n".join(old), "new_str": "\n".join(new)})
                state = "outside"
            else:
                new.append(line)

    if state != "outside":
        raise filetools.ToolError(
            "unterminated SEARCH/REPLACE block — the ==== divider or >>>> REPLACE "
            "closing marker is missing"
        )
    # Models often leave one trailing newline on each side; that is structural
    # noise, so trim exactly one blank edge line from each side.
    for b in blocks:
        for key in ("old_str", "new_str"):
            if b[key].startswith("\n"):
                b[key] = b[key][1:]
            if b[key].endswith("\n"):
                b[key] = b[key][:-1]
    if not blocks:
        raise filetools.ToolError("no SEARCH/REPLACE blocks found inside <edit_file>")
    return blocks


# --------------------------------------------------------------- bg jobs

@dataclass
class Job:
    id: str
    label: str
    started: float
    proc: object = None
    done: bool = False
    exit_code: int | None = None
    stdout: list[str] = field(default_factory=list)
    stderr: list[str] = field(default_factory=list)
    timed_out: bool = False
    error: str = ""

    def snapshot(self, tail: int = 60) -> dict:
        def tailof(buf: list[str]) -> str:
            txt = "".join(buf)
            lines = txt.split("\n")
            return "\n".join(lines[-tail:]) if len(lines) > tail else txt

        return {
            "id": self.id,
            "label": self.label,
            "running": not self.done,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "elapsed_s": round(time.monotonic() - self.started, 1),
            "stdout": tailof(self.stdout),
            "stderr": tailof(self.stderr),
            "error": self.error,
        }


class JobRegistry:
    """In-memory background jobs. Survives across requests, dies with the server."""

    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def start(self, command: str, cwd: str | None, shell: str | None,
              timeout: float | None) -> Job:
        import subprocess

        job_id = uuid.uuid4().hex[:6]
        job = Job(id=job_id, label=command.strip().split("\n")[0][:70], started=time.monotonic())

        def reader(stream, buf) -> None:
            for chunk in iter(lambda: stream.readline(), ""):
                with self._lock:
                    buf.append(chunk)
                    if len(buf) > 4000:
                        del buf[:1000]

        def runner() -> None:
            try:
                proc = subprocess.Popen(
                    command,
                    shell=True,
                    executable=filetools_shell(shell),
                    cwd=cwd or None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                job.proc = proc
                t_out = threading.Thread(target=reader, args=(proc.stdout, job.stdout), daemon=True)
                t_err = threading.Thread(target=reader, args=(proc.stderr, job.stderr), daemon=True)
                t_out.start()
                t_err.start()
                try:
                    code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    code = proc.wait()
                    with self._lock:
                        job.timed_out = True
                with self._lock:
                    job.exit_code = code
            except Exception as exc:  # noqa: BLE001 - surfaced to the model
                with self._lock:
                    job.error = str(exc)
            finally:
                with self._lock:
                    job.done = True

        with self._lock:
            self._jobs[job_id] = job
        threading.Thread(target=runner, daemon=True).start()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def kill(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
        if not job or not job.proc or job.done:
            return False
        try:
            job.proc.kill()
            return True
        except Exception:
            return False

    def all(self) -> list[dict]:
        with self._lock:
            jobs = list(self._jobs.values())
        return [j.snapshot(tail=5) for j in jobs]


def filetools_shell(name: str | None) -> str:
    allowed = {"/bin/bash", "/bin/sh", "/bin/zsh", "/bin/fish", "/usr/bin/fish", "/usr/bin/zsh"}
    if not name:
        return "/bin/bash"
    name = name.strip()
    if "/" in name:
        return name if name in allowed else "/bin/bash"
    for cand in (f"/bin/{name}", f"/usr/bin/{name}"):
        if cand in allowed:
            return cand
    return "/bin/bash"


# ----------------------------------------------------------------- dispatch

def run_tag(raw: str, defaults: dict | None = None) -> str:
    """Execute one tag and return the text to send back. Never raises."""
    defaults = defaults or {}
    try:
        return _dispatch(raw, defaults)
    except filetools.ToolError as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001
        return f"internal error: {type(exc).__name__}: {exc}"


def _dispatch(raw: str, defaults: dict) -> str:
    m = _SELF_RE.match(raw) or _BODY_RE.match(raw)
    if not m:
        return f"error: could not parse tag: {raw[:80]}"

    name = m.group("name").lower()
    attrs = parse_attrs(m.group("attrs") or "")
    body = m.groupdict().get("body") or ""

    path = attrs.get("path") or defaults.get("cwd") or ""
    expand = lambda p: filetools.os.path.expanduser(p) if p else p  # noqa: E731

    if name == "list_dir":
        return filetools.list_dir(expand(path) or ".")

    if name == "view_file":
        return filetools.view_file(
            expand(path),
            start=_as_int(attrs.get("start")),
            end=_as_int(attrs.get("end")),
            full=_as_bool(attrs.get("full")),
        )

    if name == "create_file":
        content = _dedent_body(body)
        return filetools.create_file(
            expand(path), content, overwrite=_as_bool(attrs.get("overwrite"))
        )

    if name == "edit_file":
        blocks = parse_blocks(body)
        return filetools.edit_file(
            expand(path), blocks,
            replace_all=_as_bool(attrs.get("replace_all")),
            dry_run=_as_bool(attrs.get("dry_run")),
        )

    if name == "insert_file":
        content = _dedent_body(body)
        return filetools.insert_file(
            expand(path), content,
            at_line=_as_int(attrs.get("at_line")),
            after=attrs.get("after"),
            dry_run=_as_bool(attrs.get("dry_run")),
        )

    if name in ("execute_command", "execute_bg"):
        command = _dedent_body(body).strip()
        if not command:
            return "error: empty command"
        if name == "execute_bg":
            return _run_bg(command, attrs, defaults)
        return _run_sync(command, attrs, defaults)

    if name == "check_job":
        return _check_job(attrs)

    if name == "kill_job":
        return _kill_job(attrs)

    return f"error: unknown tag <{name}>"


def _dedent_body(body: str) -> str:
    """Strip one leading newline and common indentation from tag content."""
    if body.startswith("\n"):
        body = body[1:]
    if body.endswith("\n"):
        body = body[:-1]
    lines = body.split("\n")
    indents = [len(l) - len(l.lstrip()) for l in lines if l.strip()]
    if indents:
        cut = min(indents)
        if cut:
            lines = [l[cut:] if len(l) >= cut else l for l in lines]
    return "\n".join(lines)


REGISTRY = JobRegistry()
BACKGROUND = False  # set by server when a job-capable server is in use


def _run_sync(command: str, attrs: dict, defaults: dict) -> str:
    import server  # late import: server owns run_command + truncation

    cwd = attrs.get("cwd") or defaults.get("cwd")
    timeout = _as_int(attrs.get("timeout"), int(defaults.get("timeout", 60))) or 60
    shell = attrs.get("shell") or defaults.get("shell")
    result = server.run_command(command, cwd, min(timeout, 600), shell)

    lines = [
        "<command_result>",
        f"command: {command}",
        f"exit_code: {result['exit_code']}"
        + ("" if not result.get("timed_out") else " (timed out)"),
        f"duration: {result['duration_ms']}ms",
    ]
    if result.get("truncated"):
        lines.append("note: output truncated")
    if result.get("stdout"):
        lines += ["", "stdout:", result["stdout"].rstrip()]
    if result.get("stderr"):
        lines += ["", "stderr:", result["stderr"].rstrip()]
    if not result.get("stdout") and not result.get("stderr"):
        lines += ["", "(no output)"]
    lines.append("</command_result>")
    return "\n".join(lines)


def _run_bg(command: str, attrs: dict, defaults: dict) -> str:
    cwd = filetools.os.path.expanduser(
        attrs.get("cwd") or defaults.get("cwd") or filetools.os.getcwd()
    )
    shell = attrs.get("shell") or defaults.get("shell")
    timeout = _as_int(attrs.get("timeout"), None)
    job = REGISTRY.start(command, cwd, shell, timeout)
    return (
        f"<job_started>\nid: {job.id}\ncommand: {command}\n"
        f"cwd: {cwd}\n"
        + (f"timeout: {timeout}s\n" if timeout else "timeout: none\n")
        + f"check with: <check_job id=\"{job.id}\"/>\n</job_started>"
    )


def _check_job(attrs: dict) -> str:
    job_id = (attrs.get("id") or "").strip()
    if not job_id:
        jobs = REGISTRY.all()
        if not jobs:
            return "<job_status>\n(no background jobs)\n</job_status>"
        return "<job_status>\n" + "\n".join(
            f'{j["id"]}: {"running" if j["running"] else "done"} {j["elapsed_s"]}s '
            f'({j["label"][:40]})'
            for j in jobs
        ) + "\n</job_status>"

    job = REGISTRY.get(job_id)
    if not job:
        return f"error: no job with id {job_id}"
    snap = job.snapshot()
    out = [
        "<job_status>",
        f'id: {snap["id"]}',
        f'state: {"running" if snap["running"] else "finished"}',
        f'elapsed: {snap["elapsed_s"]}s',
    ]
    if not snap["running"]:
        out.append(f'exit_code: {snap["exit_code"]}')
        if snap["timed_out"]:
            out.append("timed_out: true")
    if snap["stdout"]:
        out += ["", "stdout:", snap["stdout"].rstrip()]
    if snap["stderr"]:
        out += ["", "stderr:", snap["stderr"].rstrip()]
    if snap["error"]:
        out += ["", f'error: {snap["error"]}']
    out.append("</job_status>")
    return "\n".join(out)


def _kill_job(attrs: dict) -> str:
    job_id = (attrs.get("id") or "").strip()
    if not job_id:
        return "error: kill_job needs id"
    ok = REGISTRY.kill(job_id)
    return f"<job_killed>\nid: {job_id}\n{'killed' if ok else 'not running'}\n</job_killed>"
