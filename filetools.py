#!/usr/bin/env python3
"""filetools.py — file view/create/edit/insert, tag-driven, no JSON layer.

Extracted from editor_tools v4 and stripped to the parts the tag protocol
needs: no CLI, no JSON payloads, no argument parsing. The matching engine
(exact -> normalized -> structural, unique-match required) is unchanged.

Design rules carried over:
  1. Disk is only touched by create/edit/insert.
  2. Matching never goes fuzzy. Zero matches or >1 match is a hard error.
  3. Every mutation writes a timestamped backup first.
  4. Edits are validated against the original content, then applied
     back-to-front, so a multi-block edit is atomic.
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import stat
import time
import unicodedata

MAX_VIEW_CHARS = 16000
HEAD_TAIL_LINES = 60
BACKUP_DIR_NAME = ".editor_tools_backups"
MAX_BACKUPS_PER_FILE = 20
MAX_DIFF_LINES = 400
DIFF_CONTEXT_LINES = 3
NEAREST_MATCH_THRESHOLD = 0.6
NEAREST_MATCH_WINDOW_SLACK = 4


class ToolError(Exception):
    """User/model-correctable error."""


# ---------------------------------------------------------------- normalizing

_QUOTE_MAP = {
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
}
_DASH_MAP = {c: "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212"}
_SPACE_MAP = {c: " " for c in "\u00a0\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f\u3000"}


def _normalize(text: str) -> str:
    """Layer 2: smart quotes, unicode dashes, NBSP, trailing space, tabs->4sp."""
    text = unicodedata.normalize("NFKC", text)
    trans = {}
    trans.update({ord(k): v for k, v in _QUOTE_MAP.items()})
    trans.update({ord(k): v for k, v in _DASH_MAP.items()})
    trans.update({ord(k): v for k, v in _SPACE_MAP.items()})
    text = text.translate(trans).replace("\t", "    ")
    return "\n".join(ln.rstrip() for ln in text.split("\n"))


def _norm_struct(line: str) -> str:
    """Layer 3 per line: all leading/trailing space gone, internal collapsed."""
    return " ".join(line.split())


def _collapse_blank_lines(lines: list[str]) -> list[str]:
    out, prev = [], False
    for ln in lines:
        blank = ln.strip() == ""
        if blank and prev:
            continue
        out.append(ln)
        prev = blank
    return out


def _struct_span_count(content_lines: list[str], old_lines: list[str], start: int) -> int:
    targets = [l for l in _collapse_blank_lines([_norm_struct(l) for l in old_lines]) if l]
    if not targets:
        return len(old_lines)
    span, ti = 0, 0
    for j in range(start, len(content_lines)):
        if ti >= len(targets):
            break
        ln = _norm_struct(content_lines[j])
        if ln == "":
            span += 1
        elif ln == targets[ti]:
            ti += 1
            span += 1
        else:
            break
    return span if span and ti >= len(targets) else len(old_lines)


def _struct_matches(content_lines: list[str], old_lines: list[str]) -> list[int]:
    norm_c = [_norm_struct(l) for l in content_lines]
    collapsed_c, to_orig, prev = [], [], False
    for i, ln in enumerate(norm_c):
        blank = ln == ""
        if blank and prev:
            continue
        collapsed_c.append(ln)
        to_orig.append(i)
        prev = blank

    old = _collapse_blank_lines([_norm_struct(l) for l in old_lines])
    while old and old[0] == "":
        old.pop(0)
    while old and old[-1] == "":
        old.pop()
    if not old:
        return []

    n = len(old)
    return [
        to_orig[i]
        for i in range(len(collapsed_c) - n + 1)
        if collapsed_c[i:i + n] == old
    ]


# ------------------------------------------------------------------ io basics

def _read_raw(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="strict", newline="") as f:
            return f.read()
    except UnicodeDecodeError:
        with open(path, "rb") as f:
            head = f.read(4096)
        hint = "likely binary or UTF-16" if b"\x00" in head else "not UTF-8 (latin-1 or cp1252?)"
        raise ToolError(f"'{path}' is {hint}. Only UTF-8 text is supported.")


def _detect_eol(text: str) -> str:
    crlf = text.count("\r\n")
    return "\r\n" if crlf > (text.count("\n") - crlf) else "\n"


def _write_raw(path: str, text: str, eol: str) -> None:
    if eol == "\r\n":
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _backup(path: str) -> str:
    bdir = os.path.join(os.path.dirname(os.path.abspath(path)) or ".", BACKUP_DIR_NAME)
    os.makedirs(bdir, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = os.path.basename(path)
    dest = os.path.join(bdir, f"{base}.{stamp}.bak")
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(bdir, f"{base}.{stamp}.{i}.bak")
        i += 1
    shutil.copy2(path, dest)

    existing = sorted(
        (f for f in os.listdir(bdir) if f.startswith(base + ".")),
        key=lambda f: os.path.getmtime(os.path.join(bdir, f)),
    )
    for old in existing[:-MAX_BACKUPS_PER_FILE] if len(existing) > MAX_BACKUPS_PER_FILE else []:
        try:
            os.remove(os.path.join(bdir, old))
        except OSError:
            pass
    return dest


# ----------------------------------------------------------------- stats/diff

def _diff_body(before: str, after: str, path: str) -> list[str]:
    d = list(difflib.unified_diff(
        before.split("\n"), after.split("\n"),
        fromfile=path, tofile=path, n=DIFF_CONTEXT_LINES, lineterm="",
    ))
    return d[2:] if d else []


def _diff_text(body: list[str]) -> str:
    if not body:
        return ""
    if len(body) > MAX_DIFF_LINES:
        extra = len(body) - MAX_DIFF_LINES
        body = body[:MAX_DIFF_LINES] + [f"... ({extra} more diff lines omitted)"]
    return "\n".join(body)


def _line_count(text: str) -> int:
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)


def _stats(before: str, after: str, body: list[str]) -> str:
    added = sum(1 for l in body if l.startswith("+") and not l.startswith("+++"))
    removed = sum(1 for l in body if l.startswith("-") and not l.startswith("---"))
    first = last = None
    for line in body:
        if line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            if m:
                n = int(m.group(1))
                first = n if first is None else first
                last = n
    net = _line_count(after) - _line_count(before)
    span = ""
    if first is not None:
        end = (last + added) if last and last != first else (first + added + removed)
        span = f"\naffected_range: L{first}-L{end}"
    return (
        f"\n-- stats --\nlines_before: {_line_count(before)}"
        f"\nlines_after: {_line_count(after)}\nadded: {added}"
        f"\nremoved: {removed}\nnet: {'+' if net > 0 else ''}{net}{span}"
    )


def _result(header: str, before: str, after: str) -> str:
    body = _diff_body(before, after, "?")
    diff = _diff_text(body)
    return f"{header}\n{diff}{_stats(before, after, body)}" if diff else header + _stats(before, after, body)


# ---------------------------------------------------------------------- match

def _nearest(content: str, old: str) -> str:
    cl, ol = content.split("\n"), old.split("\n")
    n = len(ol)
    if not n:
        return ""
    best, best_i = 0.0, -1
    for ws in (n, n + NEAREST_MATCH_WINDOW_SLACK, max(1, n - NEAREST_MATCH_WINDOW_SLACK)):
        if ws > len(cl):
            continue
        for i in range(len(cl) - ws + 1):
            r = difflib.SequenceMatcher(None, old, "\n".join(cl[i:i + ws])).ratio()
            if r > best:
                best, best_i = r, i
    if best < NEAREST_MATCH_THRESHOLD or best_i < 0:
        return ""
    ws = min(n + NEAREST_MATCH_WINDOW_SLACK, len(cl) - best_i)
    snippet = "\n".join(f"{best_i + 1 + k}: {l}" for k, l in enumerate(cl[best_i:best_i + ws]))
    return f"\nClosest match (ratio {best:.2f}) at lines {best_i + 1}-{best_i + ws}:\n{snippet}"


def _span(content: str, old: str) -> tuple[int, int, str | None]:
    """Exact -> normalized -> structural. Requires exactly one match."""
    count = content.count(old)
    if count == 1:
        i = content.index(old)
        return i, i + len(old), None
    if count > 1:
        raise ToolError(
            f"old_str matches {count} locations. Add more surrounding lines, "
            f"or pass replace_all=\"true\".\n--- old was ---\n{old}"
        )

    cl, ol = content.split("\n"), old.split("\n")
    norm_c = [_normalize(l) for l in cl]
    norm_o = [_normalize(l) for l in ol]
    n = len(norm_o)
    hits = [i for i in range(len(norm_c) - n + 1) if norm_c[i:i + n] == norm_o]
    if len(hits) == 1:
        i = hits[0]
        start = len("\n".join(cl[:i])) + (1 if i else 0)
        return start, start + len("\n".join(cl[i:i + n])), "normalized whitespace/quotes"
    if len(hits) > 1:
        raise ToolError(f"old_str matches {len(hits)} locations after normalization. Add context.")

    shits = _struct_matches(cl, ol)
    if len(shits) == 1:
        i = shits[0]
        span = _struct_span_count(cl, ol, i)
        start = len("\n".join(cl[:i])) + (1 if i else 0)
        return start, start + len("\n".join(cl[i:i + span])), "structural (indentation ignored)"
    if len(shits) > 1:
        raise ToolError(f"old_str matches {len(shits)} locations after structural matching. Add context.")

    raise ToolError(
        "old_str not found after exact, normalized, and structural matching. "
        "Re-view the file and copy old_str verbatim.\n"
        f"--- old was ---\n{old}" + _nearest(content, old)
    )


def _all_spans(content: str, old: str) -> list[tuple[int, int]]:
    spans, pos = [], 0
    while True:
        i = content.find(old, pos)
        if i == -1:
            break
        spans.append((i, i + len(old)))
        pos = i + len(old)
    if spans:
        return spans

    cl, ol = content.split("\n"), old.split("\n")
    norm_c = [_normalize(l) for l in cl]
    norm_o = [_normalize(l) for l in ol]
    n = len(norm_o)
    for i in range(len(norm_c) - n + 1):
        if norm_c[i:i + n] == norm_o:
            start = len("\n".join(cl[:i])) + (1 if i else 0)
            spans.append((start, start + len("\n".join(cl[i:i + n]))))
    if spans:
        return spans

    for i in _struct_matches(cl, ol):
        span = _struct_span_count(cl, ol, i)
        start = len("\n".join(cl[:i])) + (1 if i else 0)
        spans.append((start, start + len("\n".join(cl[i:i + span]))))
    if spans:
        return spans

    raise ToolError("old_str not found anywhere.\n" + _nearest(content, old))


# --------------------------------------------------------------------- verbs

def view_file(path: str, start: int | None = None, end: int | None = None,
              full: bool = False) -> str:
    if os.path.isdir(path):
        return list_dir(path)
    if not os.path.isfile(path):
        raise ToolError(f"'{path}' does not exist")

    text = _read_raw(path).replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    total = len(lines)
    if total == 0:
        return "(empty file)"

    explicit = start is not None or end is not None
    s = max(1, start or 1)
    e = total if (end is None or end == -1) else min(total, end)
    if s > total:
        raise ToolError(f"start line {s} beyond end of file ({total} lines)")

    joined = "\n".join(lines[s - 1:e])
    if not full and not explicit and len(joined) > MAX_VIEW_CHARS:
        head = lines[:HEAD_TAIL_LINES]
        tail = lines[-HEAD_TAIL_LINES:]
        omitted = total - len(head) - len(tail)
        return (
            "\n".join(head)
            + f"\n\n... [{omitted} lines omitted of {total} total — "
              f"use start/end for a range, or full=\"true\"] ...\n\n"
            + "\n".join(tail)
        )
    return joined


def list_dir(path: str, max_depth: int = 2) -> str:
    if not os.path.isdir(path):
        raise ToolError(f"'{path}' is not a directory")
    ignore = {"node_modules", "__pycache__", "venv", ".git", BACKUP_DIR_NAME}
    out = [path.rstrip("/") + "/"]

    def walk(d: str, depth: int, prefix: str) -> None:
        try:
            names = sorted(os.listdir(d))
        except PermissionError:
            out.append(f"{prefix}[permission denied]")
            return
        for name in names:
            if name in ignore or name.startswith("."):
                continue
            full = os.path.join(d, name)
            is_dir = os.path.isdir(full)
            out.append(f"{prefix}{name}{'/' if is_dir else ''}")
            if is_dir and depth < max_depth:
                walk(full, depth + 1, prefix + "  ")

    walk(path, 1, "  ")
    return "\n".join(out)


def create_file(path: str, content: str, overwrite: bool = False) -> str:
    if os.path.exists(path) and not overwrite:
        raise ToolError(
            f"'{path}' already exists. Use <edit_file>, or pass overwrite=\"true\" "
            "if a full rewrite is really intended."
        )
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)

    executable = content.startswith("#!")
    if executable:
        st = os.stat(path)
        os.chmod(path, st.st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return (
        f"Created '{path}' ({_line_count(content)} lines, "
        f"{len(content.encode('utf-8'))} bytes"
        f"{', executable' if executable else ''})"
    )


def edit_file(path: str, edits: list[dict], replace_all: bool = False,
              dry_run: bool = False) -> str:
    """edits: [{old_str, new_str}, ...] validated against the original."""
    if not os.path.isfile(path):
        raise ToolError(f"'{path}' does not exist")
    if not edits:
        raise ToolError("no SEARCH/REPLACE blocks provided")

    for i, e in enumerate(edits, 1):
        if not e.get("old_str"):
            raise ToolError(f"block #{i}: SEARCH section is empty")
        if e["old_str"] == e["new_str"]:
            raise ToolError(f"block #{i}: SEARCH and REPLACE are identical")

    raw = _read_raw(path)
    eol = _detect_eol(raw)
    content = raw.replace("\r\n", "\n")

    spans: list[tuple[int, int, int, str | None]] = []
    if replace_all:
        for i, e in enumerate(edits):
            for s, end in _all_spans(content, e["old_str"]):
                spans.append((s, end, i, None))
    else:
        for i, e in enumerate(edits):
            try:
                s, end, note = _span(content, e["old_str"])
            except ToolError as err:
                raise ToolError(f"block #{i + 1} of {len(edits)}: {err}")
            for s2, e2, *_ in spans:
                if s < e2 and s2 < end:
                    raise ToolError(f"block #{i + 1} overlaps an earlier block — merge them")
            spans.append((s, end, i, note))

    if not spans:
        raise ToolError("no matches found")

    spans.sort(key=lambda t: t[0])
    for j in range(1, len(spans)):
        if spans[j][0] < spans[j - 1][1]:
            raise ToolError("overlapping matches — old_str occurrences overlap")

    out = content
    for s, end, i, _ in sorted(spans, key=lambda t: t[0], reverse=True):
        out = out[:s] + edits[i]["new_str"] + out[end:]

    notes = [n for *_, n in spans if n]
    tag = (
        f"\n({len(notes)} of {len(spans)} match(es) used {sorted(set(notes))[0]})"
        if notes else ""
    )
    header = (
        f"DRY RUN - '{path}': {len(spans)} change(s) validated, nothing written{tag}"
        if dry_run
        else f"Edited '{path}' ({len(spans)} change{'s' if len(spans) != 1 else ''}){tag}"
    )

    body = _diff_body(content, out, path)
    rendered = f"{header}\n{_diff_text(body)}{_stats(content, out, body)}"
    if dry_run:
        return rendered

    _backup(path)
    _write_raw(path, out, eol)
    return rendered


def insert_file(path: str, content: str, at_line: int | None = None,
                after: str | None = None, dry_run: bool = False) -> str:
    if not os.path.isfile(path):
        raise ToolError(f"'{path}' does not exist")
    if (at_line is None) == (after is None):
        raise ToolError('insert_file needs exactly one of at_line="N" or after="text"')

    raw = _read_raw(path)
    eol = _detect_eol(raw)
    text = raw.replace("\r\n", "\n")
    lines = text.split("\n")
    trailing = text.endswith("\n")
    if trailing:
        lines = lines[:-1]
    total = len(lines)

    if at_line is not None:
        if at_line < 1 or at_line > total + 1:
            raise ToolError(f"at_line {at_line} out of range (file has {total} lines)")
        pos = at_line - 1
    else:
        _s, end, _note = _span(text, after)
        pos = text[:end].count("\n")
        if not text[:end].endswith("\n"):
            pos += 1

    block = content.split("\n")
    new_text = "\n".join(lines[:pos] + block + lines[pos:]) + ("\n" if trailing else "")

    header = (
        f"DRY RUN - insert into '{path}' at line {pos + 1}, nothing written"
        if dry_run
        else f"Inserted into '{path}' at line {pos + 1} ({len(block)} line{'s' if len(block) != 1 else ''})"
    )
    body = _diff_body(text, new_text, path)
    rendered = f"{header}\n{_diff_text(body)}{_stats(text, new_text, body)}"
    if not dry_run:
        _backup(path)
        _write_raw(path, new_text, eol)
    return rendered
