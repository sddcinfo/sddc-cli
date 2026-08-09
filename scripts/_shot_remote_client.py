#!/usr/bin/env python
"""Render the CUSTOMER-box remote-support view (Enable + read-aloud PIN).

On the admin box the remote card shows the fleet device table; the customer view
only renders when role != admin. We route-mock /api/admin/remote/status (and
/enable) so we can screenshot the simple client box in both off and on states.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import urllib.request


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _wait_up(port: int) -> None:
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"https://127.0.0.1:{port}/healthz", timeout=2, context=ctx):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("console did not come up")


def main() -> int:
    os.environ["SDDC_ADMIN_CONSOLE_DIR"] = tempfile.mkdtemp(prefix="client-shot-")
    import uvicorn

    from sddc.admin_console import auth
    from sddc.admin_console.app import build_app
    from sddc.admin_console.tls import ensure_certs

    auth.load_or_create_secret()
    cert, key = ensure_certs()
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(),
            host="127.0.0.1",
            port=port,
            ssl_certfile=str(cert),
            ssl_keyfile=str(key),
            log_level="warning",
            access_log=False,
        )
    )
    threading.Thread(target=server.run, daemon=True).start()
    _wait_up(port)
    base = f"https://127.0.0.1:{port}"

    from playwright.sync_api import sync_playwright

    # customer status: off, then on with a TTL (the PIN shows after Enable)
    state = {"active": False}

    def handle_status(route):
        body = {
            "role": "customer",
            "support": ({"active": True, "expires_in_s": 3600} if state["active"] else {"active": False}),
        }
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    def handle_enable(route):
        state["active"] = True
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"enabled": True, "pin": "4729"}))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            ignore_https_errors=True, viewport={"width": 760, "height": 900}, device_scale_factor=2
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
        page.route("**/api/admin/remote/status", handle_status)
        page.route("**/api/admin/remote/enable", handle_enable)
        page.goto(f"{base}/", wait_until="networkidle")
        page.wait_for_selector("#remote-card", timeout=10000)
        page.wait_for_timeout(800)
        page.query_selector("#remote-card").screenshot(path="/tmp/client-off.png")
        # click Enable to reveal the read-aloud PIN, then shot the on state
        btn = page.query_selector("#remote-card button.btn-primary")
        if btn:
            btn.click()
            page.wait_for_timeout(800)
            page.query_selector("#remote-card").screenshot(path="/tmp/client-on.png")
        browser.close()

    server.should_exit = True
    print("screenshots: /tmp/client-off.png /tmp/client-on.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
