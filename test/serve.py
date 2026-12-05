#!/usr/bin/env python3
"""Static file server for the mock chat page, on 8766.

Kept separate from server.py so the CORS origin in the test is a real one
(file:// sends Origin: null, which browsers block).
"""

from __future__ import annotations

import functools
import http.server
import pathlib
import socketserver

# Project root, not test/ — the mock page loads ../extension/content.js.
ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8766


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        pass  # quiet


class Server(socketserver.TCPServer):
    # Without this, a port left in TIME_WAIT by a previous test run makes the
    # next run fail with "Address already in use" for a minute or more.
    allow_reuse_address = True


def main() -> None:
    handler = functools.partial(Handler, directory=str(ROOT))
    with Server(("127.0.0.1", PORT), handler) as httpd:
        print(f"mock page: http://127.0.0.1:{PORT}/test/mock-chat.html")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
