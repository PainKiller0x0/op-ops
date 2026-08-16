#!/usr/bin/env python3
"""Guard and recover Xunlei authorization without consuming refresh tokens."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import pathlib
import re
import subprocess
import time
import urllib.error
import urllib.request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

OPENLIST_URL = "http://127.0.0.1:5244"
OPENLIST_TOKEN_FILE = pathlib.Path("/etc/xunlei-token-bridge.env")
AUTH_URL = "http://127.0.0.1:8024/oauth/xunlei?name=xunlei_737763560&strm_mode=origin&auth_route=original"
ORIGINAL_CALLBACK_PREFIX = "https://smartstrm.0x69.win/oauth/xunlei/callback"
LOCAL_CALLBACK_PREFIX = "http://127.0.0.1:8024/oauth/xunlei/callback"
AUTH_PROFILE = pathlib.Path("/root/.cache/xunlei-auth-profile")
STATE_FILE = pathlib.Path("/run/xunlei-auto-auth.state")
AUTH_LOCK = pathlib.Path("/run/xunlei-auto-auth.lock")
COOLDOWN_SECONDS = 600
HEALTH_PATH = "/\u8fc5\u96f7/videos/\u756a"

REAUTH_MARKERS = (
    "invalid_grant",
    "userinfo_expired",
    "refresh token expired",
    "refresh_token expired",
    "empty token",
    "login info expired",
)

MANUAL_MARKERS = (
    "\u9a8c\u8bc1\u7801",
    "\u77ed\u4fe1",
    "\u8f93\u5165\u624b\u673a",
    "\u5b9e\u540d\u8ba4\u8bc1",
    "\u767b\u5f55\u4fe1\u606f\u5df2\u8fc7\u671f",
)


def load_openlist_token() -> str:
    for line in OPENLIST_TOKEN_FILE.read_text(encoding="utf-8").splitlines():
        if line.startswith("OPENLIST_ADMIN_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("OPENLIST_ADMIN_TOKEN is missing")


def request_openlist(path: str, body: dict) -> tuple[int, str, dict]:
    token = load_openlist_token()
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        OPENLIST_URL + path,
        data=encoded,
        method="POST",
        headers={
            "Authorization": token,
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read().decode("utf-8", errors="replace")
            try:
                return response.status, raw, json.loads(raw)
            except json.JSONDecodeError:
                return response.status, raw, {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return exc.code, raw, {}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConnectionError(str(exc)) from exc


def classify_probe_failure(status: int, raw: str) -> str:
    text = raw.lower()
    if status in (401, 403):
        # An OpenList admin-token failure is configuration trouble, not an
        # Xunlei reauthorization signal.
        return "configuration"
    if any(marker in text for marker in REAUTH_MARKERS):
        return "reauth_required"
    if status >= 500:
        return "transient"
    return "unknown"


def probe_openlist() -> tuple[str, str]:
    body = {
        "path": HEALTH_PATH,
        "password": "",
        "page": 1,
        "per_page": 1,
        "refresh": True,
    }
    try:
        status, raw, result = request_openlist("/api/fs/list", body)
    except ConnectionError as exc:
        return "transient", str(exc)

    if status == 200 and result.get("code") in (None, 200):
        data = result.get("data")
        if isinstance(data, dict) and data.get("content") is not None:
            return "healthy", "OpenList can list the Xunlei library"

    message = str(result.get("message") or raw[:300])
    return classify_probe_failure(status, message), message


def notify_user(message: str) -> None:
    app_id = os.environ.get("QQBOT_APP_ID", "")
    app_secret = os.environ.get("QQBOT_APP_SECRET", "")
    openid = os.environ.get("QQBOT_OPENID", "")
    if not (app_id and app_secret and openid):
        logging.warning("QQ notification is not configured")
        return
    try:
        request = urllib.request.Request(
            "https://bots.qq.com/app/getAppAccessToken",
            data=json.dumps({"appId": app_id, "clientSecret": app_secret}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            access = json.loads(response.read()).get("access_token", "")
        if not access:
            raise RuntimeError("QQ bot access token is empty")
        payload = {
            "content": message,
            "msg_type": 0,
            "msg_seq": int(time.time() * 1000) % (1 << 31),
        }
        request = urllib.request.Request(
            f"https://api.sgroup.qq.com/v2/users/{openid}/messages",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"QQBot {access}",
            },
        )
        with urllib.request.urlopen(request, timeout=15):
            pass
        logging.info("notification sent")
    except Exception:
        logging.exception("QQ notification failed")


def safe_page_url(page) -> str:
    from urllib.parse import urlsplit, urlunsplit
    parts = urlsplit(page.url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def page_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=5000)[:4000]
    except Exception:
        return ""


def contains_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def run_auto_auth() -> str:
    from playwright.sync_api import sync_playwright

    AUTH_PROFILE.mkdir(parents=True, exist_ok=True)
    os.chmod(AUTH_PROFILE, 0o700)
    context = None
    clicked = False
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(AUTH_PROFILE),
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
                viewport={"width": 1280, "height": 900},
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(AUTH_URL, wait_until="domcontentloaded", timeout=45000)

            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                current_text = page_text(page)
                current_title = page.title()
                current_url = page.url

                # Xunlei only accepts SmartStrm's registered callback host.
                # That host currently serves the documentation site, so take
                # the returned code/state URL and feed the exact same query
                # back through the local SmartStrm callback.
                if current_url.startswith(ORIGINAL_CALLBACK_PREFIX):
                    from urllib.parse import urlsplit, urlunsplit
                    parts = urlsplit(current_url)
                    local_url = urlunsplit(("http", "127.0.0.1:8024", parts.path, parts.query, parts.fragment))
                    logging.info("received registered Xunlei callback; completing it locally")
                    page.goto(local_url, wait_until="domcontentloaded", timeout=45000)
                    continue

                if "oauth_success" in current_url or current_url.startswith(LOCAL_CALLBACK_PREFIX):
                    return "callback"

                if contains_any(current_title + "\n" + current_text, MANUAL_MARKERS):
                    logging.warning("persistent Xunlei session needs manual verification")
                    return "manual"

                if not clicked and "xunlei" in current_url.lower():
                    clicked = bool(page.evaluate("""() => {
                        const allowed = ["\u540c\u610f", "\u540c\u610f\u5e76\u7ee7\u7eed", "\u6388\u6743", "\u5141\u8bb8", "\u786e\u8ba4"];
                        const elements = [...document.querySelectorAll(
                          "button, a, input[type=submit]"
                        )];
                        const target = elements.find((el) => {
                          const text = (el.innerText || el.value || "").trim();
                          return allowed.includes(text);
                        });
                        if (!target) return false;
                        target.click();
                        return true;
                    }"""))
                    if clicked:
                        logging.info("authorization confirmation clicked")

                page.wait_for_timeout(1000)

            logging.warning("authorization flow timed out at %s", safe_page_url(page))
            return "timeout"
    except Exception:
        logging.exception("automatic authorization failed")
        return "error"
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                logging.exception("failed to close Playwright context")


def start_bridge() -> None:
    result = subprocess.run(
        ["systemctl", "start", "xunlei-token-bridge.service"],
        timeout=60,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "token bridge start failed")


def restart_smartstrm() -> None:
    """Reload SmartStrm after an OAuth callback changes its on-disk token."""
    result = subprocess.run(
        ["podman", "restart", "smartstrm-vps"],
        timeout=90,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "SmartStrm restart failed")


def wait_for_healthy(timeout_seconds: int = 45) -> tuple[bool, str]:
    deadline = time.monotonic() + timeout_seconds
    last = "not checked"
    while time.monotonic() < deadline:
        state, message = probe_openlist()
        last = f"{state}: {message}"
        if state == "healthy":
            return True, last
        time.sleep(3)
    return False, last


def read_last_attempt() -> int:
    try:
        return int(STATE_FILE.read_text(encoding="ascii").strip() or "0")
    except (OSError, ValueError):
        return 0


def write_last_attempt(now: int) -> None:
    STATE_FILE.write_text(str(now), encoding="ascii")
    os.chmod(STATE_FILE, 0o600)


def main() -> int:
    now = int(time.time())
    if now - read_last_attempt() < COOLDOWN_SECONDS:
        return 0

    AUTH_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with AUTH_LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        state, message = probe_openlist()
        logging.info("Xunlei health=%s: %s", state, message)

        if state == "healthy":
            return 0
        if state == "transient":
            logging.warning("transient health failure; skip reauthorization")
            return 0
        if state == "configuration":
            logging.error("OpenList admin-token/configuration failure; skip Xunlei reauthorization")
            notify_user("Xunlei health check found an OpenList configuration failure.")
            return 1
        if state != "reauth_required":
            logging.warning("unclassified health failure; skip automatic authorization")
            return 1

        logging.warning("confirmed Xunlei authorization failure; starting browser recovery")
        outcome = run_auto_auth()
        write_last_attempt(now)

    if outcome != "callback":
        if outcome == "manual":
            notify_user("Xunlei authorization needs manual phone verification.")
        else:
            notify_user(f"Xunlei automatic authorization did not complete: {outcome}.")
        return 1

    try:
        start_bridge()
        # The bridge may defer while this auto-auth unit is still active. The
        # OAuth callback has already written SmartStrm's fresh token, so make
        # sure the long-running process reloads it before health verification.
        restart_smartstrm()
        ok, message = wait_for_healthy()
        if ok:
            logging.info("automatic authorization verified: %s", message)
            return 0
        logging.error("authorization callback completed but health check failed: %s", message)
        notify_user("Xunlei callback completed, but OpenList is still unavailable.")
        return 1
    except Exception:
        logging.exception("post-authorization synchronization failed")
        notify_user("Xunlei authorization completed, but token synchronization failed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
