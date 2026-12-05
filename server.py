#!/usr/bin/env python3
"""Watcher execution server.

A tiny localhost-only HTTP server the browser extension calls when the chat
model emits an <execute_command>...</execute_command> tag.

    uv run server.py          # or: python3 server.py

Endpoints:
    GET  /health    -> liveness check
    POST /execute   -> {"command": "...", "cwd": "...", "timeout": 60}

Auth: every /execute call needs `Authorization: Bearer <token>`.
The token is read from $WATCHER_TOKEN, or generated once into .watcher_token.
"""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import sys
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tagparse  # noqa: E402  (needs the path insert above)

HOST = "127.0.0.1"
PORT = int(os.environ.get("WATCHER_PORT", "8765"))
MAX_BODY = 1 << 20  # 1 MiB
MAX_OUTPUT = 200_000  # chars kept per stream
DEFAULT_TIMEOUT = 60.0
MAX_TIMEOUT = 600.0

TOKEN_FILE = Path(__file__).resolve().with_name(".watcher_token")

# Origins allowed to call this server, beyond extension origins. Set
# WATCHER_ALLOWED_ORIGINS="http://127.0.0.1:8766" for local test pages.
EXTRA_ORIGINS = {
    o.strip()
    for o in os.environ.get("WATCHER_ALLOWED_ORIGINS", "").split(",")
    if o.strip()
}


def load_token() -> str:
    env = os.environ.get("WATCHER_TOKEN")
    if env:
        return env.strip()
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text().strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    TOKEN_FILE.write_text(token + "\n")
    TOKEN_FILE.chmod(0o600)
    return token


TOKEN = load_token()


def _is_failed_output(out: str) -> bool:
    """True when one tag's output means 'stop, don't run the next tag'.

    Covers the shapes run_tag() can return: a plain `error:` / `internal
    error:` string, and a <command_result> with a non-zero (or missing)
    exit_code / a timeout. A command that prints the word 'error' in its
    stdout is NOT a failure — only the structured exit_code counts there.
    """
    text = (out or "").strip()
    if text.startswith("error:") or text.startswith("internal error:"):
        return True
    m = re.search(r"exit_code:\s*(\d+|None)", text)
    if m:
        return m.group(1) != "0"
    return "(timed out)" in text


def truncate(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_OUTPUT:
        return text, False
    half = MAX_OUTPUT // 2
    dropped = len(text) - (half * 2)
    return f"{text[:half]}\n\n... [{dropped} chars trimmed] ...\n\n{text[-half:]}", True


ALLOWED_SHELLS = {"/bin/bash", "/bin/sh", "/bin/zsh", "/bin/fish", "/usr/bin/fish", "/usr/bin/zsh"}


def resolve_shell(name: str | None) -> str:
    """Map a friendly shell name to an executable, defaulting to bash."""
    if not name:
        return "/bin/bash"
    name = name.strip()
    if not name:
        return "/bin/bash"
    if "/" in name:
        return name if name in ALLOWED_SHELLS else "/bin/bash"
    for candidate in (f"/bin/{name}", f"/usr/bin/{name}"):
        if candidate in ALLOWED_SHELLS:
            return candidate
    return "/bin/bash"


def run_command(command: str, cwd: str | None, timeout: float, shell: str | None = None) -> dict:
    started = time.monotonic()
    workdir = os.path.expanduser(cwd) if cwd else None
    try:
        proc = subprocess.run(
            command,
            shell=True,
            executable=resolve_shell(shell),
            cwd=workdir,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = _as_text(exc.stdout)
        stderr = _as_text(exc.stderr)
        out, cut_out = truncate(stdout)
        err, cut_err = truncate(stderr)
        return {
            "ok": False,
            "exit_code": None,
            "timed_out": True,
            "stdout": out,
            "stderr": err,
            "truncated": cut_out or cut_err,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "error": f"killed after {timeout:g}s",
        }

    stdout, cut_out = truncate(proc.stdout)
    stderr, cut_err = truncate(proc.stderr)
    return {
        "ok": proc.returncode == 0,
        "exit_code": proc.returncode,
        "timed_out": False,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": cut_out or cut_err,
        "duration_ms": round((time.monotonic() - started) * 1000),
    }


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value


class Handler(BaseHTTPRequestHandler):
    server_version = "Watcher/0.1"

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{self.log_date_time_string()}] {fmt % args}", flush=True)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        allowed = origin.startswith(("moz-extension://", "chrome-extension://")) or origin in EXTRA_ORIGINS
        if allowed:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:
        if self.path == "/health":
            self._json(200, {"ok": True, "service": "watcher", "port": PORT})
            return
        if self.path == "/jobs":
            if not self._authorized():
                self._json(401, {"error": "invalid or missing token"})
                return
            self._json(200, {"ok": True, "jobs": tagparse.REGISTRY.all()})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path not in ("/execute", "/tag"):
            self._json(404, {"error": "not found"})
            return
        if not self._authorized():
            self._json(401, {"error": "invalid or missing token"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._json(400, {"error": "bad content-length"})
            return
        if length <= 0 or length > MAX_BODY:
            self._json(400, {"error": "bad body size"})
            return

        try:
            payload = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json(400, {"error": "invalid json"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a json object"})
            return

        if self.path == "/tag":
            self._handle_tag(payload)
            return

        command = payload.get("command")
        if not isinstance(command, str) or not command.strip():
            self._json(400, {"error": "`command` must be a non-empty string"})
            return

        cwd = payload.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            self._json(400, {"error": "`cwd` must be a string"})
            return
        if cwd and not Path(os.path.expanduser(cwd)).is_dir():
            self._json(400, {"error": f"cwd does not exist: {cwd}"})
            return

        timeout = payload.get("timeout", DEFAULT_TIMEOUT)
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            timeout = DEFAULT_TIMEOUT
        timeout = min(float(timeout), MAX_TIMEOUT)

        shell = payload.get("shell")
        if shell is not None and not isinstance(shell, str):
            self._json(400, {"error": "`shell` must be a string"})
            return

        print(
            f"  -> {command!r}  (cwd={cwd or os.getcwd()}, timeout={timeout:g}s, shell={resolve_shell(shell)})",
            flush=True,
        )
        result = run_command(command, cwd, timeout, shell)
        print(f"  <- exit={result['exit_code']} in {result['duration_ms']}ms", flush=True)
        self._json(200, result)

    def _handle_tag(self, payload: dict) -> None:
        """Execute a tag string (or several) and return the combined output."""
        raw = payload.get("tag")
        if not isinstance(raw, str) or not raw.strip():
            self._json(400, {"error": "`tag` must be a non-empty string"})
            return

        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
        timeout = payload.get("timeout")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
            timeout = DEFAULT_TIMEOUT
        shell = payload.get("shell") if isinstance(payload.get("shell"), str) else None

        defaults = {"cwd": cwd, "timeout": min(float(timeout), MAX_TIMEOUT), "shell": shell}

        tags = tagparse.find_tags(raw)
        if not tags:
            self._json(
                200,
                {"ok": False, "output": f"error: no supported tag found in {len(raw)} chars"},
            )
            return
        if len(tags) > 20:
            self._json(400, {"error": f"too many tags in one call ({len(tags)}); send at most 20"})
            return

        started = time.monotonic()
        chunks: list[str] = []
        ran = 0
        stopped_on_error = False
        for i, (_s, _e, tag) in enumerate(tags):
            printable = tag.strip().split("\n")[0][:100]
            print(f"  tag> {printable}", flush=True)
            out = tagparse.run_tag(tag, defaults)
            chunks.append(f"<result>{out}</result>")
            ran += 1
            if _is_failed_output(out):
                stopped_on_error = True
                skipped = len(tags) - i - 1
                if skipped:
                    chunks.append(
                        f"<result>stopped: {skipped} tag(s) skipped after "
                        f"error in tag {i + 1} of {len(tags)}</result>"
                    )
                break

        elapsed = round((time.monotonic() - started) * 1000)
        print(f"  tag< {ran} tag(s) in {elapsed}ms", flush=True)
        self._json(
            200,
            {
                "ok": not stopped_on_error,
                "count": ran,
                "total": len(tags),
                "stopped_on_error": stopped_on_error,
                "duration_ms": elapsed,
                "output": "\n".join(chunks),
            },
        )

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return secrets.compare_digest(header[7:].strip(), TOKEN)


PID_FILE = Path(__file__).resolve().with_name(".watcher.pid")


def main() -> None:
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print(f"Port {PORT} is already in use — another watcher server is running.")
            print("Stop it with: ./watcherctl stop")
            raise SystemExit(1)
        raise

    PID_FILE.write_text(str(os.getpid()))
    print(f"Watcher execution server on http://{HOST}:{PORT}")
    print(f"PID: {os.getpid()}  (pidfile: {PID_FILE.name})")
    print(f"Token: {TOKEN}")
    print(f"Token file: {TOKEN_FILE}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        server.server_close()
        PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
