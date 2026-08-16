#!/usr/bin/env python3
"""Loopback-only SmartStrm OAuth relay.

The bundled SmartStrm build emits its vendor callback host.  Xunlei accepts
the historical loopback callback, so this small relay keeps the browser
session on 127.0.0.1 and rewrites only OAuth Location headers.
"""

from __future__ import annotations

import http.client
import http.server
import re
from urllib.parse import parse_qs, urlsplit


UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = 8024
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8027

OLD_CALLBACK = "https://smartstrm.0x69.win/oauth/xunlei/callback"
LOCAL_CALLBACK = "http://127.0.0.1:8024/oauth/xunlei/callback"

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


def rewrite_location(value: str) -> str:
    """Rewrite raw and percent-encoded callback forms without touching tokens."""
    value = value.replace(OLD_CALLBACK, LOCAL_CALLBACK)
    value = value.replace(
        "https%3A%2F%2Fsmartstrm.0x69.win%2Foauth%2Fxunlei%2Fcallback",
        "http%3A%2F%2F127.0.0.1%3A8024%2Foauth%2Fxunlei%2Fcallback",
    )
    return value


def preserve_vendor_callback(path: str) -> bool:
    """Keep the vendor callback for the fallback flow.

    Xunlei currently rejects loopback redirect_uri values even though older
    SmartStrm flows used them successfully.  Passing auth_route=original lets
    the user complete authorization against SmartStrm's registered callback;
    the resulting callback URL can then be pasted into the loopback callback.
    """
    query = parse_qs(urlsplit(path).query)
    return query.get("auth_route", [""])[0].lower() == "original"


class RelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self) -> None:  # noqa: N802
        self._proxy(False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._proxy(True)

    def do_POST(self) -> None:  # noqa: N802
        self._proxy(False)

    def _proxy(self, head_only: bool) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        connection = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=60)
        try:
            headers = {}
            for name, value in self.headers.items():
                if name.lower() in HOP_BY_HOP or name.lower() in {"host", "content-length", "accept-encoding"}:
                    continue
                headers[name] = value
            headers["Host"] = f"{UPSTREAM_HOST}:{UPSTREAM_PORT}"
            headers["Accept-Encoding"] = "identity"
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            payload = b"" if head_only else response.read()

            self.send_response(response.status, response.reason)
            for name, value in response.getheaders():
                lower = name.lower()
                if lower in HOP_BY_HOP or lower in {"content-length", "content-encoding"}:
                    continue
                if lower == "location" and not preserve_vendor_callback(self.path):
                    value = rewrite_location(value)
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)
        finally:
            connection.close()

    def log_message(self, format: str, *args: object) -> None:
        # Never log query strings: OAuth callbacks contain access/refresh tokens.
        path = urlsplit(self.path).path
        print(f"xunlei-auth-relay: {self.command} {path}", flush=True)


def main() -> None:
    server = http.server.ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), RelayHandler)
    print(f"Xunlei auth relay listening on {LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
