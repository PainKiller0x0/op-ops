#!/usr/bin/env python3
"""Keep the rotating Xunlei token shared by OpenList and SmartStrm.

The script intentionally never logs access/refresh tokens.  OpenList is used
as the persistent storage owner; if SmartStrm refreshes first, the API update
path is used and the final token returned by OpenList is copied back.
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import logging
import os
import pathlib
import re
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import yaml


SMART_CONFIG = pathlib.Path("/opt/smartstrm/config/config.yaml")
OPENLIST_DB = pathlib.Path("/opt/openlist/data/data.db")
OPENLIST_URL = "http://127.0.0.1:5244"
XUNLEI_TOKEN_URL = "https://xluser-ssl.xunlei.com/v1/auth/token"
XUNLEI_CLIENT_ID = "aQsAi7Urv8UIIDwJ"
OPENLIST_STORAGE_ID = 2
OPENLIST_TOKEN_FILE = pathlib.Path("/etc/xunlei-token-bridge.env")
BRIDGE_STATE_FILE = pathlib.Path("/etc/xunlei-token-bridge-state.json")
LOCK_FILE = pathlib.Path("/run/xunlei-token-bridge.lock")
AUTH_LOCK_FILE = pathlib.Path("/run/xunlei-auto-auth.lock")
CATCHUP_TRIGGER_URL = os.environ.get(
    "SMARTSTRM_CATCHUP_TRIGGER_URL", "http://127.0.0.1:18098/trigger"
)
REFRESH_LEAD_SECONDS = 10 * 60


class SmartStrmBusy(RuntimeError):
    pass


def token_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12] if value else "-"


def jwt_exp(value: str) -> int:
    try:
        part = value.split(".")[1]
        part += "=" * ((4 - len(part) % 4) % 4)
        return int(json.loads(base64.urlsafe_b64decode(part)).get("exp", 0))
    except (IndexError, ValueError, TypeError, json.JSONDecodeError):
        return 0


def load_openlist_admin_token() -> str:
    for line in OPENLIST_TOKEN_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("OPENLIST_ADMIN_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("OPENLIST_ADMIN_TOKEN is missing")


def read_smartstrm() -> tuple[dict, dict]:
    document = yaml.safe_load(SMART_CONFIG.read_text(encoding="utf-8")) or {}
    storage = next(
        item for item in document.get("storages", []) if item.get("driver") == "xunlei"
    )
    return document, storage


def read_openlist_db() -> dict:
    with sqlite3.connect(OPENLIST_DB) as connection:
        row = connection.execute(
            "select addition from x_storages where id = ?", (OPENLIST_STORAGE_ID,)
        ).fetchone()
    if not row:
        raise RuntimeError(f"OpenList storage {OPENLIST_STORAGE_ID} was not found")
    addition = row[0]
    return json.loads(addition) if isinstance(addition, str) else addition


def api_json(method: str, path: str, body: dict | None = None) -> dict:
    token = load_openlist_admin_token()
    encoded = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    request = urllib.request.Request(
        OPENLIST_URL + path,
        data=encoded,
        method=method,
        headers={
            "Authorization": token,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"OpenList API HTTP {exc.code}: {detail}") from exc
    if result.get("code") not in (None, 200):
        raise RuntimeError(f"OpenList API code {result.get('code')}: {result.get('message')}")
    return result


def openlist_storage() -> dict:
    result = api_json("GET", f"/api/admin/storage/get?id={OPENLIST_STORAGE_ID}")
    data = result.get("data") or {}
    addition = data.get("addition")
    if isinstance(addition, str):
        data = dict(data)
        data["addition"] = json.loads(addition)
    return data


def openlist_tokens(data: dict) -> tuple[str, str]:
    addition = data.get("addition") or {}
    return addition.get("access_token", ""), addition.get("refresh_token", "")


def atomically_write_smartstrm(document: dict, access: str, refresh: str) -> None:
    for item in document.get("storages", []):
        if item.get("driver") == "xunlei":
            item["access_token"] = access
            item["refresh_token"] = refresh
    directory = SMART_CONFIG.parent
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=directory, prefix=".config.yaml.", delete=False
    ) as handle:
        yaml.safe_dump(document, handle, allow_unicode=True, sort_keys=False)
        temporary = pathlib.Path(handle.name)
    os.chmod(temporary, SMART_CONFIG.stat().st_mode & 0o777)
    os.replace(temporary, SMART_CONFIG)


def smartstrm_busy() -> bool:
    """Return true when a client still has a live SmartStrm connection."""
    try:
        result = subprocess.run(
            ["ss", "-Htn", "state", "established"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        # Fail closed: a token refresh can wait for the next check, but a
        # false negative here could interrupt an active stream.
        return True
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) >= 5 and re.search(r":(?:8024|8025)$", fields[3]):
            return True
    return False


def smartstrm_ready() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 8025), timeout=2):
            return True
    except OSError:
        return False


def wait_smartstrm_ready(timeout_seconds: int = 60) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "not listening"
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", 8025), timeout=2):
                return
        except OSError as exc:
            last_error = str(exc)
        time.sleep(1)
    raise RuntimeError(f"SmartStrm did not become ready: {last_error[:160]}")


def restart_smartstrm() -> None:
    # A stop/start gives the onefile executable time to release its extracted
    # temporary files. A fast podman restart occasionally races that cleanup
    # and leaves SmartStrm unable to rewrite _asyncio.so in /tmp.
    stop = subprocess.run(
        ["podman", "stop", "--time", "30", "smartstrm-vps"],
        check=False,
        timeout=40,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(2)
    start_error = ""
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
            try:
                wait_smartstrm_ready()
                return
            except RuntimeError as exc:
                start_error = str(exc)
        else:
            start_error = (start.stderr or "podman start failed").strip()
        time.sleep(2)
    stop_error = (stop.stderr or "").strip()
    detail = start_error or stop_error or "unknown podman error"
    raise RuntimeError(f"SmartStrm restart failed: {detail[:240]}")


def apply_smartstrm_tokens(document: dict, access: str, refresh: str) -> None:
    if smartstrm_busy():
        raise SmartStrmBusy("active SmartStrm connection")
    atomically_write_smartstrm(document, access, refresh)
    restart_smartstrm()


def trigger_smartstrm_catchup(reason: str) -> None:
    """Ask the local relay to retry all Xunlei STRM tasks after recovery."""
    request = urllib.request.Request(
        CATCHUP_TRIGGER_URL,
        data=json.dumps({"event": "reconcile", "reason": reason}).encode("utf-8"),
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read(512)
        logging.info("requested SmartStrm catch-up scan after %s", reason)
    except (OSError, urllib.error.URLError, TimeoutError) as error:
        # Token recovery must remain successful even if the optional relay is
        # temporarily down; the next scheduled SmartStrm task is still a
        # fallback.
        logging.warning("SmartStrm catch-up request skipped: %s", error)


def refresh_xunlei_tokens(refresh: str) -> tuple[str, str]:
    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": refresh,
        "client_id": XUNLEI_CLIENT_ID,
    }).encode("utf-8")
    request = urllib.request.Request(
        XUNLEI_TOKEN_URL,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Xunlei token refresh HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Xunlei token refresh failed: {type(exc).__name__}") from exc
    access = str(result.get("access_token") or "")
    next_refresh = str(result.get("refresh_token") or refresh)
    if not access or not next_refresh:
        raise RuntimeError("Xunlei token refresh returned no usable token pair")
    return access, next_refresh


def persist_openlist_refresh(data: dict, refresh: str) -> dict:
    updated = dict(data)
    addition = dict(updated.get("addition") or {})
    addition["refresh_token"] = refresh
    updated["addition"] = json.dumps(addition, ensure_ascii=False, separators=(",", ":"))
    api_json("POST", "/api/admin/storage/update", updated)
    return openlist_storage()


def update_openlist_tokens(data: dict, access: str, refresh: str) -> dict:
    updated = dict(data)
    addition = dict(updated.get("addition") or {})
    if access:
        addition["access_token"] = access
    else:
        addition.pop("access_token", None)
    addition["refresh_token"] = refresh
    updated["addition"] = json.dumps(addition, ensure_ascii=False, separators=(",", ":"))
    api_json("POST", "/api/admin/storage/update", updated)
    return openlist_storage()


def wait_for_openlist_refresh(expected: str, timeout_seconds: float = 15.0) -> dict:
    """Wait for OpenList's storage update to become visible through its API.

    The admin update endpoint can acknowledge before the storage record is
    visible to a subsequent read.  Treating that short window as a hard
    failure caused an unnecessary auth notification even though the next
    bridge tick succeeded a few seconds later.
    """
    deadline = time.monotonic() + timeout_seconds
    latest: dict = {}
    while time.monotonic() < deadline:
        latest = openlist_storage()
        if openlist_tokens(latest)[1] == expected:
            return latest
        time.sleep(0.5)
    return latest


def access_is_valid(value: str, skew_seconds: int = 180) -> bool:
    return bool(value) and jwt_exp(value) > int(time.time()) + skew_seconds


def state_label(access: str, refresh: str) -> str:
    access_part = f"access_exp={jwt_exp(access)}" if access else "access=missing"
    return f"{access_part} refresh={token_hash(refresh)}"


def load_bridge_state() -> dict:
    try:
        value = json.loads(BRIDGE_STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_bridge_state(access: str, refresh: str, pending: bool = False) -> None:
    state = {
        "refresh_hash": token_hash(refresh),
        "access_exp": jwt_exp(access),
        "pending": pending,
        "updated_at": int(time.time()),
    }
    temporary = BRIDGE_STATE_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.chmod(temporary, 0o600)
    os.replace(temporary, BRIDGE_STATE_FILE)


def publish_pair(
    smart_document: dict,
    open_data: dict,
    access: str,
    refresh: str,
    *,
    restart_smartstrm: bool,
) -> None:
    """Publish one freshly obtained pair without ever reverting to an old one.

    The refresh token is rotating.  OpenList is updated and verified first;
    while SmartStrm is being restarted, a pending marker prevents the next
    bridge tick from treating SmartStrm's still-old pair as authoritative.
    """
    updated_open = update_openlist_tokens(open_data, access, refresh)
    final_access, final_refresh = openlist_tokens(updated_open)
    if final_refresh != refresh:
        final_open = wait_for_openlist_refresh(refresh)
        final_access, final_refresh = openlist_tokens(final_open)
    if final_refresh != refresh:
        raise RuntimeError(
            "OpenList rejected the fresh Xunlei refresh token "
            f"(stored={token_hash(final_refresh)} expected={token_hash(refresh)})"
        )

    write_bridge_state(access, refresh, pending=restart_smartstrm)
    if restart_smartstrm:
        apply_smartstrm_tokens(smart_document, access, refresh)
        trigger_smartstrm_catchup("token recovery")
    write_bridge_state(access, refresh, pending=False)


def sync(check_only: bool = False) -> int:
    smart_document, smart = read_smartstrm()
    smart_access = smart.get("access_token", "")
    smart_refresh = smart.get("refresh_token", "")
    open_data = openlist_storage()
    open_access, open_refresh = openlist_tokens(open_data)
    state = load_bridge_state()
    smart_hash = token_hash(smart_refresh)
    open_hash = token_hash(open_refresh)
    synced_hash = state.get("refresh_hash", "")

    if not smart_refresh and not open_refresh:
        raise RuntimeError("both SmartStrm and OpenList have no Xunlei refresh token")

    # A browser callback lands in SmartStrm first.  If OpenList still has the
    # previously synchronized hash, SmartStrm is the fresh authority.
    if smart_refresh != open_refresh:
        if open_hash == synced_hash and access_is_valid(smart_access):
            source = "smartstrm"
        # Conversely, if OpenList changed its token first, preserve that new
        # token.  This also handles a driver-side refresh between bridge ticks.
        elif smart_hash == synced_hash and open_refresh:
            source = "openlist"
        elif access_is_valid(smart_access) and not open_access:
            source = "smartstrm"
        elif access_is_valid(open_access) and jwt_exp(open_access) > jwt_exp(smart_access):
            source = "openlist"
        elif smart_refresh:
            source = "smartstrm"
        else:
            source = "openlist"

        if source == "smartstrm":
            if check_only:
                logging.warning(
                    "token mismatch; SmartStrm is authoritative (%s vs %s)",
                    state_label(smart_access, smart_refresh),
                    state_label(open_access, open_refresh),
                )
                return 2
            publish_pair(
                smart_document,
                open_data,
                smart_access,
                smart_refresh,
                restart_smartstrm=False,
            )
            logging.info("persisted SmartStrm OAuth pair to OpenList (%s)", state_label(smart_access, smart_refresh))
            return 0

        effective_refresh = open_refresh
        effective_access = open_access
        if not access_is_valid(effective_access):
            if smart_refresh == effective_refresh and access_is_valid(smart_access):
                effective_access = smart_access
            else:
                if smartstrm_busy():
                    raise SmartStrmBusy("active playback while OpenList token needs refresh")
                effective_access, effective_refresh = refresh_xunlei_tokens(effective_refresh)
        if check_only:
            logging.warning("token mismatch; OpenList is authoritative (%s)", state_label(effective_access, effective_refresh))
            return 2
        publish_pair(
            smart_document,
            open_data,
            effective_access,
            effective_refresh,
            restart_smartstrm=True,
        )
        logging.info("copied OpenList OAuth pair to SmartStrm and restarted SmartStrm (%s)", state_label(effective_access, effective_refresh))
        return 0

    if not smart_refresh:
        smart_refresh = open_refresh

    # Refresh proactively, before the two-hour access token expires.  The old
    # bridge waited until expiry and then discarded the rotating refresh token
    # returned by Xunlei, which guaranteed eventual invalid_grant failures.
    if not access_is_valid(smart_access, REFRESH_LEAD_SECONDS):
        if smartstrm_busy():
            logging.info("access token is near expiry but playback is active; defer refresh")
            return 0
        if check_only:
            logging.warning("access token needs proactive refresh (%s)", state_label(smart_access, smart_refresh))
            return 2
        new_access, new_refresh = refresh_xunlei_tokens(smart_refresh)
        publish_pair(
            smart_document,
            open_data,
            new_access,
            new_refresh,
            restart_smartstrm=True,
        )
        logging.info("proactively rotated Xunlei OAuth pair (%s)", state_label(new_access, new_refresh))
        return 0

    if not smartstrm_ready():
        if smartstrm_busy():
            logging.info("SmartStrm is not listening but has an active connection; defer recovery")
            return 0
        logging.warning("tokens are in sync but SmartStrm is not listening; recovering container")
        restart_smartstrm()
        trigger_smartstrm_catchup("container recovery")
        logging.info("SmartStrm container recovered")
    else:
        if state.get("refresh_hash") != smart_hash or state.get("pending"):
            write_bridge_state(smart_access, smart_refresh, pending=False)
        logging.info("tokens in sync (%s)", state_label(smart_access, smart_refresh))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("another bridge run is active")
            return 0
        # Do not race the browser OAuth flow. The auto-auth guard holds this
        # lock exclusively while it is recovering a session.
        with AUTH_LOCK_FILE.open("w") as auth_lock:
            try:
                fcntl.flock(auth_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logging.info("automatic authorization is active; bridge run deferred")
                return 0
            try:
                return sync(args.check_only)
            except SmartStrmBusy:
                logging.info("active playback detected; token update deferred until the next idle check")
                return 0
            except Exception:
                logging.exception("token bridge failed")
                return 1


if __name__ == "__main__":
    raise SystemExit(main())
