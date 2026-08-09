#!/usr/bin/env python
"""Render + interaction-test the styled modal dialogs (confirm/alert).

Spins up a throwaway console, drives window.confirmDialog / window.alertDialog,
screenshots a destructive confirm and an alert, and asserts the keyboard/mouse
contract (Esc = cancel, Enter = confirm, backdrop click = cancel, focus on the
primary button, text-only rendering of HTML-looking input).
"""

from __future__ import annotations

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
    os.environ["SDDC_ADMIN_CONSOLE_DIR"] = tempfile.mkdtemp(prefix="modal-shot-")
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

    fails = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            ignore_https_errors=True, viewport={"width": 900, "height": 640}, device_scale_factor=2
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
        page.goto(f"{base}/", wait_until="domcontentloaded")
        page.wait_for_function("typeof window.confirmDialog === 'function'", timeout=10000)

        # destructive confirm with HTML-looking message (XSS check). Store the
        # resolved value via .then so a non-resolving promise times out (in
        # wait_for_function) rather than hanging an `await` forever.
        page.evaluate(
            "window.__pr = undefined; window.confirmDialog('Delete portal credentials?', "
            "'Remove stored sign-in for <img src=x onerror=alert(1)> network?', "
            "{ confirmLabel: 'Delete', destructive: true }).then(v => { window.__pr = v; })"
        )
        page.wait_for_selector("dialog.modal[open]", timeout=4000)
        page.wait_for_timeout(250)
        page.screenshot(path="/tmp/modal-confirm.png", clip={"x": 0, "y": 0, "width": 900, "height": 360})
        if page.evaluate("document.querySelector('.modal-message img') !== null"):
            fails.append("XSS: <img> was injected into the modal (must be text-only)")
        focused = page.evaluate("document.activeElement && document.activeElement.textContent")
        if focused != "Delete":
            fails.append(f"focus not on primary button (got {focused!r})")
        page.keyboard.press("Escape")
        page.wait_for_function("window.__pr !== undefined", timeout=3000)
        if page.evaluate("window.__pr") is not False:
            fails.append("Esc did not resolve confirm to false")

        # alert + Enter dismiss
        page.evaluate("window.alertDialog('Busy', 'A mutating job is running.')")
        page.wait_for_selector("dialog.modal[open]", timeout=4000)
        page.wait_for_timeout(200)
        page.screenshot(path="/tmp/modal-alert.png", clip={"x": 0, "y": 0, "width": 900, "height": 320})
        page.keyboard.press("Enter")
        page.wait_for_timeout(300)
        if page.evaluate("document.querySelector('dialog.modal[open]') !== null"):
            fails.append("Enter did not dismiss the alert")

        # confirm + backdrop click cancels
        page.evaluate(
            "window.__br = undefined; window.confirmDialog('Confirm', 'Proceed?', "
            "{ confirmLabel: 'OK' }).then(v => { window.__br = v; })"
        )
        page.wait_for_selector("dialog.modal[open]", timeout=4000)
        page.mouse.click(20, 20)  # top-left = backdrop, outside the centered panel
        page.wait_for_function("window.__br !== undefined", timeout=3000)
        if page.evaluate("window.__br") is not False:
            fails.append("backdrop click did not resolve confirm to false")
        browser.close()

    server.should_exit = True
    print("screenshots: /tmp/modal-confirm.png /tmp/modal-alert.png")
    if fails:
        print("FAILS:")
        for f in fails:
            print(f"  - {f}")
        return 1
    print("modal interaction contract: PASS (Esc/Enter/backdrop/focus/XSS-text-only)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
