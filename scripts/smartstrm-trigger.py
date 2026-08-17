#!/usr/bin/env python3
"""Local, debounced relay from OpenList-Ani to SmartStrm's Webhook API."""

from __future__ import annotations

import json
import logging
import os
import posixpath
import threading
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smartstrm-trigger")


def _pairs(value: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in value.split(","):
        left, separator, right = item.partition("=")
        if separator and left.strip() and right.strip():
            result[left.strip().rstrip("/") or "/"] = right.strip().rstrip("/") or "/"
    return result


class TriggerRelay:
    def __init__(self) -> None:
        self.webhook_url = os.environ.get("SMARTSTRM_WEBHOOK_URL", "").strip()
        self.task_mappings = _pairs(os.environ.get(
            "SMARTSTRM_TASK_MAPPINGS",
            "/迅雷/videos/番=迅雷-番,/迅雷/videos/电视剧=迅雷-电视剧",
        ))
        self.path_mappings = _pairs(os.environ.get(
            "SMARTSTRM_PATH_MAPPINGS",
            "/迅雷/videos/番=/videos/番,/迅雷/videos/电视剧=/videos/电视剧",
        ))
        self.debounce_seconds = max(
            1.0, float(os.environ.get("SMARTSTRM_TRIGGER_DEBOUNCE", "5"))
        )
        self._pending: dict[str, str | None] = {}
        self._condition = threading.Condition()
        threading.Thread(target=self._run, name="smartstrm-trigger", daemon=True).start()

    def enqueue(self, payload: dict) -> list[str]:
        event = str(payload.get("event") or "download.completed")
        path = str(payload.get("path") or "").strip()
        if event == "reconcile" or not path:
            tasks = list(self.task_mappings.values())
            with self._condition:
                for task in tasks:
                    self._pending[task] = None
                self._condition.notify()
            return tasks

        task = self._match(self.task_mappings, path)
        if not task:
            log.info("ignored path outside configured SmartStrm roots: %s", path)
            return []
        mapped_path = self._map_path(path)
        scan_path = posixpath.dirname(mapped_path)
        with self._condition:
            self._pending[task] = scan_path
            self._condition.notify()
        return [task]

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending:
                    self._condition.wait()
                self._condition.wait(timeout=self.debounce_seconds)
                pending = self._pending
                self._pending = {}
            for task, path in pending.items():
                try:
                    self._post_task(task, path)
                except Exception as error:
                    log.warning("SmartStrm Webhook failed for %s: %s", task, error)

    def _post_task(self, task: str, path: str | None) -> None:
        if not self.webhook_url:
            raise RuntimeError("SMARTSTRM_WEBHOOK_URL is not configured")
        task_payload: dict[str, object] = {"name": task}
        if path:
            task_payload["storage_path"] = path
        body = {"event": "a_task", "task": task_payload, "delay": 0}
        request = urllib.request.Request(
            self.webhook_url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "painkiller-op-ops-smartstrm-trigger/1.0",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read(1024)
            if response.status >= 300:
                raise RuntimeError(f"HTTP {response.status}")
        log.info("SmartStrm task queued: %s%s", task, f" path={path}" if path else "")

    @staticmethod
    def _match(mapping: dict[str, str], path: str) -> str | None:
        candidates = [root for root in mapping if path == root or path.startswith(root + "/")]
        if not candidates:
            return None
        return mapping[max(candidates, key=len)]

    def _map_path(self, path: str) -> str:
        source = max(
            (item for item in self.path_mappings if path == item or path.startswith(item + "/")),
            key=len,
            default="",
        )
        if not source:
            return path
        root = self.path_mappings[source]
        suffix = path[len(source) :].lstrip("/")
        return root + ("/" + suffix if suffix else "")


class Handler(BaseHTTPRequestHandler):
    relay: TriggerRelay

    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path != "/healthz":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._json(HTTPStatus.OK, {"ok": True})

    def do_POST(self) -> None:  # noqa: N802
        if urlsplit(self.path).path != "/trigger":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 64 * 1024)
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("JSON object required")
            tasks = self.relay.enqueue(payload)
            self._json(HTTPStatus.ACCEPTED, {"accepted": True, "tasks": tasks})
        except Exception as error:
            self._json(HTTPStatus.BAD_REQUEST, {"accepted": False, "error": str(error)})

    def _json(self, status: HTTPStatus, payload: dict) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args) -> None:
        log.debug("%s - %s", self.address_string(), format % args)


def main() -> int:
    if not os.environ.get("SMARTSTRM_WEBHOOK_URL", "").strip():
        raise SystemExit("SMARTSTRM_WEBHOOK_URL is required")
    host = os.environ.get("SMARTSTRM_TRIGGER_HOST", "127.0.0.1")
    port = int(os.environ.get("SMARTSTRM_TRIGGER_PORT", "18098"))
    relay = TriggerRelay()
    Handler.relay = relay
    server = ThreadingHTTPServer((host, port), Handler)
    log.info("SmartStrm trigger relay listening on %s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
