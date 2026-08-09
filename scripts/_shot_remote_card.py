#!/usr/bin/env python
"""Render just the remote-support card from THIS repo's static, for design work.

Spins up a throwaway TLS console (build_app), signs in with a minted cookie, and
screenshots the #remote-card element at a desktop viewport. role=admin is read
from this user's ~/.config/sddc/remote/role, and the device list populates from
Cloudflare if CF creds are exported into the environment before running.

Usage:
    python scripts/_shot_remote_card.py [width] [height]
"""

from __future__ import annotations

import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_up(port: int, timeout: float = 20.0) -> None:
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    deadline = time.time() + timeout
    url = f"https://127.0.0.1:{port}/healthz"
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2, context=ctx):  # noqa: S310
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("console did not come up")


def main() -> int:
    width = int(sys.argv[1]) if len(sys.argv) > 1 else 1440
    height = int(sys.argv[2]) if len(sys.argv) > 2 else 900

    tmp = tempfile.mkdtemp(prefix="remote-shot-")
    os.environ["SDDC_ADMIN_CONSOLE_DIR"] = tmp

    import uvicorn

    from sddc.admin_console import auth
    from sddc.admin_console.app import build_app
    from sddc.admin_console.tls import ensure_certs

    auth.load_or_create_secret()
    cert, key = ensure_certs()
    port = _free_port()
    config = uvicorn.Config(
        build_app(),
        host="127.0.0.1",
        port=port,
        ssl_certfile=str(cert),
        ssl_keyfile=str(key),
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    _wait_up(port)
    base = f"https://127.0.0.1:{port}"

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            ignore_https_errors=True, viewport={"width": width, "height": height}, device_scale_factor=2
        )
        ctx.add_cookies(
            [
                {
                    "name": auth.SESSION_COOKIE,
                    "value": auth.issue_cookie(),
                    "url": f"{base}/",
                    "secure": True,
                    "httpOnly": True,
                    "sameSite": "Strict",
                }
            ]
        )
        page = ctx.new_page()
        page.goto(f"{base}/", wait_until="networkidle")
        page.wait_for_selector("#remote-card", timeout=10000)
        page.wait_for_timeout(2000)  # let the async /status refresh populate devices
        card = page.query_selector("#remote-card")
        box = card.bounding_box() if card else None
        card.screenshot(path="/tmp/remote-card.png")
        page.screenshot(path="/tmp/remote-full.png", full_page=True)
        title = page.query_selector("#remote-card h4")
        print(
            f"viewport={width}x{height} card_w={round(box['width']) if box else '?'} "
            f"title={title.inner_text() if title else '?'!r} "
            f"devices={len(page.query_selector_all('.remote-device'))}"
        )
        browser.close()

    server.should_exit = True
    thread.join(timeout=5)
    print("screenshots: /tmp/remote-card.png /tmp/remote-full.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
