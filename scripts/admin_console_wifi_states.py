#!/usr/bin/env python
"""Browser regression suite for the merged mode panel + mode-aware Wi-Fi cards.

Starts the real console (throwaway dir, TLS, direct-minted session cookie,
same pattern as admin_console_shot.py) and drives the REAL page while
intercepting every endpoint the mode panel and the WAN card read, so each
mode / ownership / coherence state renders without touching the box:

  * the mode/link matrix: each active mode sets the header #app-link label,
    href, and hidden state atomically (splat needs a viewer URL; imagegen and
    switching/unknown hide the link)
  * the switcher rows: active -> pill + Reapply, undeployed -> disabled row
    with no switch action, switching -> buttons disabled
  * the right pane: per-mode detail; splat full field surface; degraded splat
    keeps the full surface UNDER a warning; unreadable splat status renders
    unknown (never coherent idle); field AP up outside splat mode renders the
    warning + AP down recovery
  * dialogs: precondition_failed 409 shows the server detail (not "Busy
    undefined"); busy 409 shows the running job id
  * reload-during-job: a running gpu:* or splat:* job re-attaches the log
  * WAN card: ownership-first rendering (unchanged behavior re-asserted)

Run directly (prints a JSON report, exit 1 on failure) or via
tests/test_admin_console_wifi_states.py (auto-skips without chromium).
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

SCRIBE_RADIO = {"owner": "scribe", "scribe_ssid": "Dell Meeting 9416"}
SPLAT_RADIO = {"owner": "splat", "scribe_ssid": "Dell Meeting 9416"}
WAN_OK = {
    "wired": {"iface": "enP7s7", "up": True, "lease": "192.168.1.168/24", "default_route": True},
    "wifi": {"iface": "wlan_sta", "up": False, "connectivity": "none"},
    "ap": {"iface": "wlP9s9", "channel": 6, "station_count": 2},
    "active_default": "enP7s7",
    "prefer_sta": False,
}
SPLAT_IDLE = {
    "state": "none",
    "mode": {"splat_active": False},
    "ap": {"managed": True, "state": "deactivated"},
    "pod": {"running": False},
    "mdns": {"unit_active": False},
}
SPLAT_ACTIVE = {
    "state": "ok",
    "mode": {"splat_active": True},
    "ap": {
        "managed": True,
        "state": "activated",
        "ssid": "splatfarm-field",
        "band": "5g",
        "channel": 44,
        "security": "owe",
        "clients": [],
    },
    "pod": {"running": True},
    "mdns": {"unit_active": True, "fingerprint": "ab" * 16},
    "viewer": {"url": "https://10.42.0.1/viewer?token=tok"},
}
SYSTEM_OK = {"main": "reachable", "state": "ok", "detail": "ok", "backends": {}}


def mode_model(current: str = "coder", switching: bool = False, undeployed: tuple = ()) -> dict:
    modes = []
    for name, label, desc in (
        ("coder", "Coder (shared)", "Coding model and meeting transcription share the GPU."),
        ("dedicated", "Dedicated coding", "Full GPU to the coding model."),
        ("imagegen", "Image generation", "The GPU runs image generation (SwarmUI)."),
        ("splat", "Splat 3D", "OpenSplat training and the field Wi-Fi."),
        ("aidp", "AI Data Platform", "The AI Data Platform demo stack."),
    ):
        modes.append(
            {
                "name": name,
                "label": label,
                "description": desc,
                "active": name == current,
                "deployed": name not in undeployed,
            }
        )
    return {"current": current, "switching": switching, "modes": modes}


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
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(  # noqa: S310
                f"https://127.0.0.1:{port}/healthz", timeout=2, context=ctx
            ):
                return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("console did not come up")


def _start_local_server() -> str:
    tmp = tempfile.mkdtemp(prefix="admin-wifi-states-")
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
    threading.Thread(target=server.run, daemon=True).start()
    _wait_up(port)
    return f"https://127.0.0.1:{port}"


class _Mocks:
    """Mutable route targets so a scenario can flip state mid-session.

    Every endpoint the mode panel and the WAN card read is mocked; unmocked
    routes would hit whatever the HOST really runs and make scenarios flaky.
    A payload of None serves a 502.
    """

    def __init__(self) -> None:
        self.gpu: dict | None = mode_model("coder")
        self.radio: dict | None = SCRIBE_RADIO
        self.wan: dict | None = WAN_OK
        self.splat: dict | None = SPLAT_IDLE
        self.system: dict | None = SYSTEM_OK
        self.imagegen: dict | None = {"state": "ok", "text": "SwarmUI idle"}
        self.profiles: dict | None = {"profiles": []}
        self.warp: dict | None = {"available": False}
        self.jobs: dict | None = {"jobs": []}
        self.post_responses: dict[str, tuple[int, dict]] = {}

    def install(self, page) -> None:
        def _serve(payload):
            def handler(route):
                if route.request.method == "POST":
                    path = route.request.url.split("?")[0]
                    for suffix, (status, body) in self.post_responses.items():
                        if path.endswith(suffix):
                            route.fulfill(status=status, content_type="application/json", body=json.dumps(body))
                            return
                    route.fulfill(
                        status=200, content_type="application/json", body='{"job_id":"jX","status":"running"}'
                    )
                    return
                if payload is None:
                    route.fulfill(status=502, content_type="application/json", body='{"error":"down"}')
                else:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

            return handler

        page.route("**/api/admin/gpu/status", lambda r: _serve(self.gpu)(r))
        page.route("**/api/admin/gpu/mode", lambda r: _serve(None)(r))
        page.route("**/api/admin/radio", lambda r: _serve(self.radio)(r))
        page.route("**/api/admin/wan/status", lambda r: _serve(self.wan)(r))
        page.route("**/api/admin/wan/profiles", lambda r: _serve(self.profiles)(r))
        page.route("**/api/admin/warp/status", lambda r: _serve(self.warp)(r))
        page.route("**/api/admin/splat/status", lambda r: _serve(self.splat)(r))
        page.route("**/api/admin/splat/ap-down", lambda r: _serve(None)(r))
        page.route("**/api/admin/system/status", lambda r: _serve(self.system)(r))
        page.route("**/api/admin/imagegen/status", lambda r: _serve(self.imagegen)(r))
        page.route("**/api/admin/jobs", lambda r: _serve(self.jobs)(r))
        page.route("**/api/admin/jobs/j1", lambda r: _serve({"id": "j1", "status": "running"})(r))
        page.route(
            "**/api/admin/jobs/j1/log",
            lambda r: r.fulfill(status=200, content_type="text/plain", body="streaming line 1\n"),
        )


def _check(report: list, name: str, ok: bool, detail: str = "") -> bool:
    report.append({"check": name, "ok": bool(ok), "detail": detail})
    return bool(ok)


def run() -> int:
    base = _start_local_server()

    from playwright.sync_api import sync_playwright

    from sddc.admin_console import auth

    report: list[dict] = []
    ok = True
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(ignore_https_errors=True, viewport={"width": 1440, "height": 2200})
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
        page.clock.install()
        mocks = _Mocks()
        mocks.install(page)

        def render() -> None:
            page.goto(f"{base}/", wait_until="domcontentloaded")
            page.wait_for_selector("#gpu-card .mode-list", timeout=15000)
            page.clock.fast_forward(1000)
            page.wait_for_function(
                "() => document.querySelectorAll('#gpu-card .mode-row').length >= 5",
                timeout=15000,
            )

        def poll_tick() -> None:
            page.clock.fast_forward(31_000)
            page.wait_for_timeout(300)

        panel = page.locator("#gpu-card")
        detail = page.locator("#gpu-card .mode-detail")
        app_link = page.locator("#app-link")
        ap_pill = page.locator("#wan-card .wan-pill-ap")
        wan_headline = page.locator("#wan-card .wan-headline")
        scan_disc = page.locator("#wan-card .wan-disclosure-scan")

        # ── 1. coder active: link + detail + switcher shape ─────────
        render()
        ok &= _check(
            report,
            "coder_app_link",
            app_link.is_visible() and "Meeting Scribe" in app_link.inner_text(),
            app_link.inner_text() if app_link.is_visible() else "hidden",
        )
        ok &= _check(
            report, "coder_detail_app_row", "Meeting Scribe app" in detail.inner_text(), detail.inner_text()[:150]
        )
        ok &= _check(report, "coder_detail_hotspot", "Dell Meeting 9416" in detail.inner_text())
        ok &= _check(
            report,
            "switcher_has_active_and_reapply",
            panel.locator(".mode-row", has_text="Coder").locator("button", has_text="Reapply").count() == 1,
        )
        ok &= _check(report, "switcher_switch_count", panel.locator("button", has_text="Switch").count() == 4)
        ok &= _check(report, "wan_ap_pill_ssid", "Dell Meeting 9416" in ap_pill.inner_text(), ap_pill.inner_text())

        # ── 2. aidp active ───────────────────────────────────────────
        mocks.gpu = mode_model("aidp")
        poll_tick()
        ok &= _check(report, "aidp_app_link", "AI Data Platform" in app_link.inner_text(), app_link.inner_text())
        ok &= _check(report, "aidp_open_console_row", "Open AI Data Platform console" in detail.inner_text())
        ok &= _check(report, "aidp_reachable_row", "reachable" in detail.inner_text())

        # ── 3. imagegen: no reachable app -> link hidden ─────────────
        mocks.gpu = mode_model("imagegen")
        poll_tick()
        ok &= _check(report, "imagegen_link_hidden", not app_link.is_visible())
        ok &= _check(report, "imagegen_detail", "SwarmUI" in detail.inner_text(), detail.inner_text()[:120])

        # ── 4. switching: link hidden, buttons disabled ──────────────
        mocks.gpu = mode_model("coder", switching=True)
        poll_tick()
        ok &= _check(report, "switching_link_hidden", not app_link.is_visible())
        ok &= _check(report, "switching_buttons_disabled", panel.locator("button", has_text="Repair").is_disabled())

        # ── 5. undeployed mode: disabled row, no switch action ───────
        mocks.gpu = mode_model("coder", undeployed=("imagegen",))
        poll_tick()
        ok &= _check(
            report,
            "undeployed_pill",
            "not deployed" in panel.locator(".mode-row", has_text="Image generation").inner_text(),
        )
        ok &= _check(
            report,
            "undeployed_no_switch",
            panel.locator(".mode-row", has_text="Image generation").locator("button").count() == 0,
        )
        ok &= _check(report, "undeployed_switch_count", panel.locator("button", has_text="Switch").count() == 3)

        # ── 6. splat active with viewer: full surface + viewer link ──
        mocks.gpu = mode_model("splat")
        mocks.radio = SPLAT_RADIO
        mocks.splat = SPLAT_ACTIVE
        poll_tick()
        ok &= _check(
            report,
            "splat_app_link_viewer",
            "Splat viewer" in app_link.inner_text() and app_link.get_attribute("href") == SPLAT_ACTIVE["viewer"]["url"],
            app_link.inner_text(),
        )
        ok &= _check(
            report,
            "splat_full_surface",
            detail.locator("button", has_text="AP up").is_visible() and "splatfarm-field" in detail.inner_text(),
        )
        ok &= _check(
            report,
            "wan_splat_state",
            "splat field AP owns the radio" in wan_headline.inner_text(),
            wan_headline.inner_text(),
        )
        ok &= _check(report, "wan_splat_hides_scan", not scan_disc.is_visible())

        # ── 7. splat without a viewer URL: link hidden ───────────────
        mocks.splat = {**SPLAT_ACTIVE, "viewer": {}}
        poll_tick()
        ok &= _check(report, "splat_no_viewer_link_hidden", not app_link.is_visible())

        # ── 8. degraded splat: warning ON TOP of the full surface ────
        mocks.splat = {**SPLAT_ACTIVE, "state": "warn", "pod": {"running": False}}
        poll_tick()
        ok &= _check(
            report,
            "degraded_warning",
            "Warning" in detail.inner_text() and "problem" in detail.inner_text(),
            detail.inner_text()[:200],
        )
        ok &= _check(report, "degraded_keeps_surface", detail.locator("button", has_text="AP down").is_visible())

        # ── 9. unknown: splat status unreadable is never coherent ────
        mocks.gpu = mode_model("coder")
        mocks.radio = SCRIBE_RADIO
        mocks.splat = None
        poll_tick()
        ok &= _check(report, "unknown_warns", "unreadable" in detail.inner_text(), detail.inner_text()[:200])

        # ── 10. mismatch: field AP up outside splat mode ─────────────
        mocks.splat = {**SPLAT_IDLE, "ap": {"managed": True, "state": "activated"}}
        poll_tick()
        ok &= _check(
            report,
            "mismatch_warns",
            "field AP still up outside splat mode" in detail.inner_text(),
            detail.inner_text()[:200],
        )
        ok &= _check(report, "mismatch_ap_down_offered", detail.locator("button", has_text="AP down").is_visible())

        # ── 11. precondition 409 dialog shows the server detail ──────
        mocks.post_responses["/splat/ap-down"] = (
            409,
            {"error": "precondition_failed", "detail": "the Dell Meeting 9416 AP owns the radio"},
        )
        detail.locator("button", has_text="AP down").click()
        page.locator("dialog[open] button.btn-primary, dialog[open] button.modal-danger").last.click()
        page.wait_for_selector("dialog[open]", timeout=5000)
        dlg_text = page.locator("dialog[open]").inner_text()
        ok &= _check(
            report,
            "precondition_dialog_detail",
            "owns the radio" in dlg_text and "undefined" not in dlg_text,
            dlg_text[:160],
        )
        page.locator("dialog[open] button").last.click()

        # ── 12. busy 409 dialog names the running job ────────────────
        mocks.post_responses["/splat/ap-down"] = (409, {"error": "busy", "running_job": "job-abc123"})
        detail.locator("button", has_text="AP down").click()
        page.locator("dialog[open] button.btn-primary, dialog[open] button.modal-danger").last.click()
        page.wait_for_selector("dialog[open]", timeout=5000)
        dlg_text = page.locator("dialog[open]").inner_text()
        ok &= _check(report, "busy_dialog_job_id", "job-abc123" in dlg_text, dlg_text[:160])
        page.locator("dialog[open] button").last.click()

        # ── 13. reload-during-job re-attaches (gpu + splat labels) ───
        for label in ("gpu:mode:aidp", "splat:ap-up"):
            mocks.splat = SPLAT_IDLE
            mocks.jobs = {"jobs": [{"id": "j1", "status": "running", "label": label}]}
            page.goto("about:blank")
            render()
            log = page.locator("#gpu-card .provision-events-log")
            page.wait_for_function(
                "() => { const l = document.querySelector('#gpu-card .provision-events-log');"
                " return l && !l.hidden && l.textContent.includes('streaming line 1'); }",
                timeout=15000,
            )
            ok &= _check(report, f"reattach_{label.split(':')[0]}", log.is_visible())
        mocks.jobs = {"jobs": []}

        # ── 14. WAN card fail-open when radio endpoint dies ──────────
        mocks.radio = None
        page.goto("about:blank")
        render()
        ok &= _check(report, "radio_down_keeps_scribe_render", "ch 6" in ap_pill.inner_text(), ap_pill.inner_text())

        browser.close()

    print(json.dumps({"ok": bool(ok), "checks": report}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(run())
