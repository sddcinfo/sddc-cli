#!/usr/bin/env python
"""Render + measure the GB10 admin console, to verify the card grid + k3s card.

Starts the real console (TLS, a throwaway console dir) in a background thread,
signs in with a directly-minted session cookie, then drives a headless browser
to screenshot the page at a wide and a narrow viewport and print the card
geometry as JSON. The geometry is how we confirm the cards actually sit side by
side when there is horizontal room (multiple distinct grid columns), rather than
trusting that the CSS "looks right".

Usage:
    python scripts/admin_console_shot.py [wide_width] [narrow_width]

    # point at an already-running console (e.g. the live :4443) instead of
    # spinning up a throwaway one; authorize with the appliance password:
    ADMIN_SHOT_URL=https://127.0.0.1:4443 \
    ADMIN_SHOT_PASSWORD=DellMeetingAdmin#### \
        python scripts/admin_console_shot.py

Reads the live cluster on this box, so the k3s card renders real nodes/pods.
"""

from __future__ import annotations

import json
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


def _small_card_columns(boxes: dict) -> int:
    """How many distinct x-positions (columns) the small status cards occupy."""
    xs = sorted({round(b["x"]) for b in boxes.values() if b})
    # Cluster x-positions that are within 12px of each other into one column.
    cols: list[float] = []
    for x in xs:
        if not cols or x - cols[-1] > 12:
            cols.append(x)
    return len(cols)


# The small (non-full-row) cards the current shell actually builds. The old
# list carried five dead ids (system/warp/ppt/security/jobs moved into the
# topbar or other cards) and the script crashed on #system-card.
SMALL_IDS = ["host-card", "software-card"]

_EDGE_TOLERANCE_PX = 1.0


def _edges(box: dict) -> tuple[float, float]:
    return box["x"], box["x"] + box["width"]


def _assert_geometry(report: dict, name: str, ok: bool, detail: str) -> None:
    report.setdefault("assertions", []).append({"check": name, "ok": bool(ok), "detail": detail})
    if not ok:
        report["failed"] = True


def _start_local_server() -> tuple[str, object, object]:
    """Spin up a throwaway TLS console; return (base_url, server, thread)."""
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
    wide = int(sys.argv[1]) if len(sys.argv) > 1 else 1600
    narrow = int(sys.argv[2]) if len(sys.argv) > 2 else 460

    live_url = os.environ.get("ADMIN_SHOT_URL")
    server = thread = None
    if live_url:
        base = live_url.rstrip("/")
    else:
        base, server, thread = _start_local_server()

    from playwright.sync_api import sync_playwright

    report: dict = {"target": base}
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            ignore_https_errors=True, viewport={"width": wide, "height": 1200}, device_scale_factor=2
        )
        if live_url:
            # Authorize against the running console with the appliance password,
            # so its Set-Cookie lands in the shared context cookie jar.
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
        page.goto(f"{base}/", wait_until="networkidle")
        page.wait_for_selector("#k3s-card", timeout=10000)
        page.wait_for_selector(".k3s-node", timeout=10000)
        page.wait_for_timeout(800)

        boxes = {
            cid: (page.query_selector(f"#{cid}").bounding_box() if page.query_selector(f"#{cid}") else None)
            for cid in SMALL_IDS
        }
        k3s_box = page.query_selector("#k3s-card").bounding_box()
        main_box = page.query_selector("main.nd-main").bounding_box()
        report["wide"] = {
            "viewport": wide,
            "small_card_columns": _small_card_columns(boxes),
            "k3s_card_width": round(k3s_box["width"]) if k3s_box else None,
            "main_width": round(main_box["width"]) if main_box else None,
            "k3s_full_width": bool(k3s_box and main_box and k3s_box["width"] > main_box["width"] * 0.9),
            "nodes": len(page.query_selector_all(".k3s-node")),
            "pods": len(page.query_selector_all(".k3s-pod")),
            "services": len(page.query_selector_all("#k3s-card .k3s-row")),
            "namespaces": len(page.query_selector_all(".k3s-ns")),
        }

        # ── Geometry assertions (exit non-zero on violation) ────────────
        # Mode panel: full row, two internal panes side by side at width.
        panel = page.query_selector("#gpu-card")
        panel_box = panel.bounding_box() if panel else None
        _assert_geometry(
            report,
            "mode_panel_spans_row",
            bool(panel_box and main_box and panel_box["width"] > main_box["width"] * 0.9),
            f"panel={panel_box and round(panel_box['width'])} main={main_box and round(main_box['width'])}",
        )
        list_box = page.query_selector("#gpu-card .mode-list")
        detail_box = page.query_selector("#gpu-card .mode-detail")
        lb = list_box.bounding_box() if list_box else None
        db = detail_box.bounding_box() if detail_box else None
        _assert_geometry(
            report,
            "mode_panes_side_by_side_wide",
            bool(
                lb
                and db
                and db["x"] > lb["x"] + lb["width"] * 0.5
                and abs(lb["width"] - db["width"]) < lb["width"] * 0.1
            ),
            f"list={lb} detail={db}",
        )
        # Header / grid / footer share edges; brand + right cluster on one row.
        topbar_inner = page.query_selector(".nd-topbar-inner")
        footer_inner = page.query_selector(".nd-footer-inner")
        tb = topbar_inner.bounding_box() if topbar_inner else None
        fb = footer_inner.bounding_box() if footer_inner else None
        for name, band in (("topbar", tb), ("footer", fb)):
            ok = bool(
                band
                and main_box
                and abs(_edges(band)[0] - _edges(main_box)[0]) <= _EDGE_TOLERANCE_PX
                and abs(_edges(band)[1] - _edges(main_box)[1]) <= _EDGE_TOLERANCE_PX
            )
            _assert_geometry(report, f"{name}_edges_align_with_grid", ok, f"band={band} main={main_box}")
        brand = page.query_selector(".nd-topbar-brand")
        right = page.query_selector(".nd-topbar-right")
        bb = brand.bounding_box() if brand else None
        rb = right.bounding_box() if right else None
        _assert_geometry(
            report,
            "topbar_brand_and_cluster_one_row",
            bool(
                bb
                and rb
                and bb["y"] < rb["y"] + rb["height"]
                and rb["y"] < bb["y"] + bb["height"]
                and rb["x"] > bb["x"] + bb["width"]
            ),
            f"brand={bb} right={rb}",
        )

        page.screenshot(path="/tmp/console-wide.png", full_page=True)
        page.query_selector("#k3s-card").screenshot(path="/tmp/console-k3s.png")
        if panel_box:
            page.screenshot(
                path="/tmp/console-top.png",
                clip={"x": 0, "y": 0, "width": wide, "height": round(panel_box["y"] + panel_box["height"]) + 40},
            )

        page.set_viewport_size({"width": narrow, "height": 1000})
        page.wait_for_timeout(400)
        nboxes = {
            cid: (page.query_selector(f"#{cid}").bounding_box() if page.query_selector(f"#{cid}") else None)
            for cid in SMALL_IDS
        }
        report["narrow"] = {
            "viewport": narrow,
            "small_card_columns": _small_card_columns(nboxes),
        }
        nlb = page.query_selector("#gpu-card .mode-list")
        ndb = page.query_selector("#gpu-card .mode-detail")
        nl = nlb.bounding_box() if nlb else None
        nd = ndb.bounding_box() if ndb else None
        _assert_geometry(
            report,
            "mode_panes_stacked_narrow",
            bool(nl and nd and nd["y"] > nl["y"] + nl["height"] * 0.5),
            f"list={nl} detail={nd}",
        )
        nmain = page.query_selector("main.nd-main").bounding_box()
        ntb = page.query_selector(".nd-topbar-inner")
        ntbb = ntb.bounding_box() if ntb else None
        _assert_geometry(
            report,
            "topbar_edges_align_with_grid_narrow",
            bool(
                ntbb
                and nmain
                and abs(_edges(ntbb)[0] - _edges(nmain)[0]) <= _EDGE_TOLERANCE_PX
                and abs(_edges(ntbb)[1] - _edges(nmain)[1]) <= _EDGE_TOLERANCE_PX
            ),
            f"band={ntbb} main={nmain}",
        )
        page.screenshot(path="/tmp/console-narrow.png", full_page=True)
        browser.close()

    if server is not None:
        server.should_exit = True
        thread.join(timeout=5)

    report["screenshots"] = ["/tmp/console-wide.png", "/tmp/console-narrow.png"]
    print(json.dumps(report, indent=2))
    return 1 if report.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
