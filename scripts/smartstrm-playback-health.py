#!/usr/bin/env python3
"""Probe the real Xunlei STRM playback path with a tiny byte range."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import pathlib
import re
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

STRM_ROOT = pathlib.Path(os.environ.get("STRM_ROOT", "/opt/smartstrm/strm"))
TARGET_DIRS = tuple(
    item.strip()
    for item in os.environ.get("TARGET_DIRS", "迅雷-番,迅雷-电视剧").split(",")
    if item.strip()
)
MAX_PER_TASK = max(1, int(os.environ.get("MAX_PER_TASK", "12")))
REQUEST_TIMEOUT = max(3, int(os.environ.get("REQUEST_TIMEOUT", "20")))
STATE_FILE = pathlib.Path(
    os.environ.get("STATE_FILE", "/var/lib/smartstrm-playback-health/state.json")
)
NOTIFY_COOLDOWN = max(300, int(os.environ.get("NOTIFY_COOLDOWN", "21600")))
USER_AGENT = "SmartStrmPlaybackHealth/1.0"


class RedirectTracker(urllib.request.HTTPRedirectHandler):
    def __init__(self) -> None:
        super().__init__()
        self.count = 0

    def http_error_301(self, req, fp, code, msg, headers):
        self.count += 1
        return super().http_error_301(req, fp, code, msg, headers)

    def http_error_302(self, req, fp, code, msg, headers):
        self.count += 1
        return super().http_error_302(req, fp, code, msg, headers)

    def http_error_303(self, req, fp, code, msg, headers):
        self.count += 1
        return super().http_error_303(req, fp, code, msg, headers)

    def http_error_307(self, req, fp, code, msg, headers):
        self.count += 1
        return super().http_error_307(req, fp, code, msg, headers)

    def http_error_308(self, req, fp, code, msg, headers):
        self.count += 1
        return super().http_error_308(req, fp, code, msg, headers)


def load_state() -> dict:
    try:
        value = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=STATE_FILE.parent, prefix=".state.", delete=False
    ) as handle:
        json.dump(state, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        temporary = pathlib.Path(handle.name)
    os.chmod(temporary, 0o600)
    os.replace(temporary, STATE_FILE)


def relative_name(path: pathlib.Path) -> str:
    try:
        return str(path.relative_to(STRM_ROOT))
    except ValueError:
        return str(path)


def discover() -> dict[str, list[pathlib.Path]]:
    result: dict[str, list[pathlib.Path]] = {}
    for name in TARGET_DIRS:
        root = STRM_ROOT / name
        if not root.is_dir():
            logging.warning("target directory missing: %s", root)
            continue
        files = sorted(
            (path for path in root.rglob("*.strm") if path.is_file()),
            key=lambda path: str(path),
        )
        if files:
            result[name] = files
    return result


def choose(files: list[pathlib.Path], cursor: int) -> tuple[list[pathlib.Path], int]:
    if len(files) <= MAX_PER_TASK:
        return files, 0

    selected: list[pathlib.Path] = []
    newest = max(files, key=lambda path: path.stat().st_mtime)
    selected.append(newest)
    start = cursor % len(files)
    for offset in range(len(files)):
        candidate = files[(start + offset) % len(files)]
        if candidate not in selected:
            selected.append(candidate)
        if len(selected) >= MAX_PER_TASK:
            break
    return selected, (start + max(1, len(selected) - 1)) % len(files)


def read_url(path: pathlib.Path) -> str:
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        value = line.strip()
        if value and not value.startswith("#"):
            return value
    raise ValueError("empty STRM")


def probe(path: pathlib.Path) -> dict:
    try:
        url = read_url(path)
        if not url.startswith(("http://", "https://")):
            raise ValueError("unsupported URL scheme")

        tracker = RedirectTracker()
        opener = urllib.request.build_opener(tracker)
        request = urllib.request.Request(
            url,
            headers={"Range": "bytes=0-1", "User-Agent": USER_AGENT},
        )
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            body = response.read(2)
            status = int(response.getcode() or 0)
            content_type = response.headers.get("Content-Type", "")
            content_range = response.headers.get("Content-Range", "")
            content_length = response.headers.get("Content-Length", "")

        total = 0
        match = re.search(r"/([0-9]+)$", content_range)
        if match:
            total = int(match.group(1))
        elif content_length.isdigit():
            total = int(content_length)

        valid_status = status == 206 or (status == 200 and total > 2)
        valid_type = not content_type.lower().startswith(("text/html", "application/json"))
        ok = bool(body) and total > 2 and valid_status and valid_type
        return {
            "ok": ok,
            "status": status,
            "redirects": tracker.count,
            "total": total,
            "reason": "ok" if ok else "invalid range response",
            "recoverable": True,
        }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "status": exc.code,
            "redirects": 0,
            "total": 0,
            "reason": "http error",
            "recoverable": True,
        }
    except ValueError as exc:
        return {
            "ok": False,
            "status": 0,
            "redirects": 0,
            "total": 0,
            "reason": str(exc),
            "recoverable": False,
        }
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return {
            "ok": False,
            "status": 0,
            "redirects": 0,
            "total": 0,
            "reason": type(exc).__name__,
            "recoverable": True,
        }


def smartstrm_busy() -> bool:
    try:
        result = subprocess.run(
            ["ss", "-Htn", "state", "established"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 5 and re.search(r":(?:8024|8025)$", fields[3]):
            return True
    return False


def smartstrm_ready() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8025), timeout=3):
            return True
    except OSError:
        return False


def restart_smartstrm() -> None:
    stop = subprocess.run(
        ["podman", "stop", "--time", "30", "smartstrm-vps"],
        check=False,
        timeout=40,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(2)
    for _ in range(2):
        start = subprocess.run(
            ["podman", "start", "smartstrm-vps"],
            check=False,
            timeout=45,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if start.returncode == 0:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if smartstrm_ready():
                    return
                time.sleep(1)
        time.sleep(2)
    detail = (start.stderr or stop.stderr or "unknown podman error").strip()
    raise RuntimeError(f"SmartStrm restart failed: {detail[:240]}")


def start_token_bridge() -> bool:
    result = subprocess.run(
        ["systemctl", "start", "xunlei-token-bridge.service"],
        check=False,
        timeout=90,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        logging.error("token bridge failed: %s", (result.stderr or "unknown error").strip()[:240])
        return False
    return True


def notify(message: str) -> None:
    path = pathlib.Path("/usr/local/sbin/xunlei-auto-auth.py")
    if not path.exists():
        return
    try:
        spec = importlib.util.spec_from_file_location("xunlei_auto_auth", path)
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.notify_user(message)
    except Exception:
        logging.exception("health notification failed")


def recover(state: dict, failure_names: list[str]) -> bool:
    now = int(time.time())
    if state.get("incident_active"):
        logging.warning("playback incident remains active; no repeated restart")
        return False

    state["incident_active"] = True
    state["incident_started"] = now
    state["last_failures"] = failure_names[:8]
    state["recovery_attempted"] = True
    save_state(state)
    notify("SmartStrm 播放链路检查失败：" + "、".join(failure_names[:3]))

    start_token_bridge()
    if smartstrm_busy():
        logging.warning("active playback detected; defer SmartStrm restart")
        notify("SmartStrm 检测到正在播放，已暂缓重载，下一轮继续检查。")
        return False

    try:
        logging.warning("restarting SmartStrm after playback probe failure")
        restart_smartstrm()
        return True
    except Exception:
        logging.exception("automatic SmartStrm recovery failed")
        notify("SmartStrm 自动恢复失败，请检查服务日志。")
        return False


def main() -> int:
    state = load_state()
    files_by_task = discover()
    if not files_by_task:
        logging.warning("no Xunlei STRM files found")
        return 0

    cursor = state.setdefault("cursor", {})
    selected: list[pathlib.Path] = []
    for task, files in files_by_task.items():
        chosen, next_cursor = choose(files, int(cursor.get(task, 0)))
        cursor[task] = next_cursor
        selected.extend(chosen)
        logging.info("task=%s files=%d selected=%d", task, len(files), len(chosen))

    failures: list[tuple[pathlib.Path, dict]] = []
    for path in selected:
        result = probe(path)
        if result["ok"]:
            logging.info(
                "ok path=%s status=%s redirects=%s total=%s",
                relative_name(path), result["status"], result["redirects"], result["total"],
            )
        else:
            failures.append((path, result))
            logging.warning(
                "failed path=%s status=%s reason=%s",
                relative_name(path), result["status"], result["reason"],
            )

    state["last_run"] = int(time.time())
    state["last_checked"] = len(selected)
    state["last_failed"] = len(failures)
    malformed = [
        (path, result) for path, result in failures if not result.get("recoverable", True)
    ]
    recoverable = [
        (path, result) for path, result in failures if result.get("recoverable", True)
    ]

    if malformed:
        malformed_names = sorted(relative_name(path) for path, _ in malformed)
        signature = hashlib.sha256("\n".join(malformed_names).encode()).hexdigest()[:16]
        if state.get("malformed_signature") != signature:
            notify("SmartStrm 发现格式异常的 STRM：" + "、".join(malformed_names[:3]))
        state["malformed_signature"] = signature
        logging.warning("malformed STRM files=%d; no SmartStrm restart", len(malformed))
    else:
        state["malformed_signature"] = ""

    if not recoverable:
        if state.get("incident_active") and not malformed:
            logging.info("playback chain recovered")
            notify("SmartStrm 播放链路已恢复。")
        state["incident_active"] = False
        state["recovery_attempted"] = False
        state["last_failures"] = []
        save_state(state)
        return 0

    names = [relative_name(path) for path, _ in recoverable]
    recover(state, names)
    save_state(state)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
