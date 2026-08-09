#!/usr/bin/env python
"""Render the GB10 admin console at specific device viewports.

Spins up a throwaway TLS console (same as admin_console_shot.py) and screenshots
it at the iPad Pro 11" landscape and iPhone Pro Max portrait viewports so the
responsive layout can be eyeballed at the exact sizes a customer would use.

Writes <name>-full.png (full scroll height) and <name>-fold.png (just the
viewport) per device into /tmp.
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import urllib.request

DEVICES = [
    # name, width, height (CSS px), scale
    ("ipad11-landscape", 1210, 834, 2),
    ("ipad11-landscape-narrow", 1194, 834, 2),
    ("iphone-promax-portrait", 440, 956, 3),
    ("iphone-promax-diag", 440, 956, 2),
    ("desktop-1440", 1440, 900, 1),
]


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


def _start_local_server() -> tuple[str, object, object]:
    tmp = tempfile.mkdtemp(prefix="admin-shot-")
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
    return f"https://127.0.0.1:{port}", server, thread


def main() -> int:
    live_url = os.environ.get("ADMIN_SHOT_URL")
    server = thread = None
    if live_url:
        base = live_url.rstrip("/")
    else:
        base, server, thread = _start_local_server()

    from playwright.sync_api import sync_playwright

    report: dict = {"target": base, "devices": []}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name, w, h, scale in DEVICES:
            ctx = browser.new_context(
                ignore_https_errors=True,
                viewport={"width": w, "height": h},
                device_scale_factor=scale,
                is_mobile=scale >= 3,
                has_touch=scale >= 3,
            )
            if live_url:
                pw = os.environ.get("ADMIN_SHOT_PASSWORD", "")
                resp = ctx.request.post(
                    f"{base}/api/admin/authorize",
                    data=json.dumps({"password": pw}),
                    headers={"content-type": "application/json"},
                )
                if not resp.ok:
                    raise RuntimeError(f"authorize failed: HTTP {resp.status}")
            else:
                from sddc.admin_console import auth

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
            # Not networkidle: the console keeps SSE/aria-live polling open, so the
            # network never goes idle and goto would time out. Wait for DOM, then
            # for the grid + cards explicitly below.
            page.goto(f"{base}/", wait_until="domcontentloaded")
            try:
                page.wait_for_selector("#k3s-card", timeout=8000)
            except Exception:
                pass
            # Wait until console.css has actually applied (the grid is live) so a
            # cold-start stylesheet race can't screenshot the un-styled fallback.
            try:
                page.wait_for_function(
                    "() => getComputedStyle(document.querySelector('main.nd-main')).display === 'grid'",
                    timeout=8000,
                )
            except Exception:
                pass
            page.wait_for_timeout(800)

            main_box = page.query_selector("main.nd-main").bounding_box()
            scroll_w = page.evaluate("document.documentElement.scrollWidth")
            client_w = page.evaluate("document.documentElement.clientWidth")
            css = page.evaluate(
                "() => { const m = document.querySelector('main.nd-main');"
                " const s = getComputedStyle(m);"
                " return {display: s.display, cols: s.gridTemplateColumns, maxWidth: s.maxWidth}; }"
            )
            # Worst horizontal overflow offenders: elements wider than the viewport.
            offenders = page.evaluate(
                "(cw) => Array.from(document.querySelectorAll('*'))"
                ".map(e => ({t: e.tagName.toLowerCase(), c: (e.className && e.className.baseVal !== undefined ? e.className.baseVal : e.className) || '', r: e.getBoundingClientRect()}))"
                ".filter(o => o.r.right > cw + 1)"
                ".map(o => ({sel: o.t + (typeof o.c === 'string' && o.c ? '.' + o.c.trim().split(/\\s+/).join('.') : ''), right: Math.round(o.r.right), width: Math.round(o.r.width)}))"
                ".sort((a,b) => b.right - a.right).slice(0, 8)",
                client_w,
            )
            if name.endswith("-diag"):
                rules = page.evaluate(
                    "() => { const out = [];"
                    " for (const ss of document.styleSheets) {"
                    "  let rs; try { rs = ss.cssRules; } catch(e) { continue; }"
                    "  const walk = (list, media) => { for (const r of list) {"
                    "   if (r.type === 4) { walk(r.cssRules, r.conditionText); }"
                    "   else if (r.selectorText && /\\.nd-main/.test(r.selectorText) && /grid-template-columns/.test(r.cssText)) {"
                    "    out.push({href: (ss.href||'inline').split('/').pop(), media: media||'', sel: r.selectorText, gtc: r.style.gridTemplateColumns}); } } };"
                    "  walk(rs, ''); } return out; }"
                )
                mq = page.evaluate(
                    "() => ({mq680: matchMedia('(max-width: 680px)').matches, mq1180: matchMedia('(max-width: 1180px)').matches, innerW: window.innerWidth})"
                )
                report.setdefault("diag", {})["nd_main_rules"] = rules
                report["diag"]["matchMedia"] = mq
            page.screenshot(path=f"/tmp/{name}-full.png", full_page=True)
            page.screenshot(path=f"/tmp/{name}-fold.png", full_page=False)
            report["devices"].append(
                {
                    "name": name,
                    "viewport": [w, h],
                    "main_width": round(main_box["width"]) if main_box else None,
                    "nd_main_css": css,
                    "scroll_width": scroll_w,
                    "client_width": client_w,
                    "h_overflow": scroll_w > client_w,
                    "overflow_offenders": offenders,
                    "full": f"/tmp/{name}-full.png",
                    "fold": f"/tmp/{name}-fold.png",
                }
            )
            ctx.close()
        browser.close()

    if server is not None:
        server.should_exit = True
        thread.join(timeout=5)

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
