"""Live admin-console inspector (manual, opt-in).

Drives a real browser against a running :4443 console and dumps every card's
title + geometry + the system-fact layout, plus full-page screenshots. Inert in
CI: it only runs when ADMIN_SHOT_URL is set. Run it against the live box:

    ADMIN_SHOT_URL=https://127.0.0.1:4443 \
    ADMIN_SHOT_PASSWORD=DellMeetingAdmin9416 \
        sddc test tests/test_admin_console_live_inspect.py -v

Writes /tmp/console-inspect.json + /tmp/console-full.png + /tmp/console-narrow.png.
"""

from __future__ import annotations

import json
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("ADMIN_SHOT_URL"), reason="live console inspector (set ADMIN_SHOT_URL)"
)


def test_inspect_live_console() -> None:
    from playwright.sync_api import sync_playwright

    base = os.environ["ADMIN_SHOT_URL"].rstrip("/")
    pw = os.environ.get("ADMIN_SHOT_PASSWORD", "")
    wide = int(os.environ.get("ADMIN_SHOT_WIDTH", "1700"))

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(
            ignore_https_errors=True, viewport={"width": wide, "height": 1500}, device_scale_factor=2
        )
        resp = ctx.request.post(
            f"{base}/api/admin/authorize",
            data=json.dumps({"password": pw}),
            headers={"content-type": "application/json"},
        )
        assert resp.ok, f"authorize failed: HTTP {resp.status}"

        page = ctx.new_page()
        page.goto(f"{base}/", wait_until="networkidle")
        page.wait_for_selector("section.settings-section", timeout=15000)
        page.wait_for_timeout(2000)  # let async card refreshes settle

        main = page.query_selector("main.nd-main").bounding_box()
        cards = []
        for s in page.query_selector_all("section.settings-section"):
            bb = s.bounding_box()
            h4 = s.query_selector("h4")
            cards.append(
                {
                    "id": s.get_attribute("id"),
                    "title": (h4.inner_text() if h4 else None),
                    "x": round(bb["x"]) if bb else None,
                    "y": round(bb["y"]) if bb else None,
                    "w": round(bb["width"]) if bb else None,
                    "full_width": bool(bb and main and bb["width"] > main["width"] * 0.9),
                }
            )

        titles = [c["title"] for c in cards if c["title"]]
        dupes = sorted({t for t in titles if titles.count(t) > 1})

        facts = page.eval_on_selector_all(
            ".system-fact",
            "els => els.map(e => ({display: getComputedStyle(e.parentElement).display,"
            " w: Math.round(e.getBoundingClientRect().width),"
            " label: (e.querySelector('.system-fact-label')||{}).textContent}))",
        )
        backend_rows = page.eval_on_selector_all(
            ".system-backend-row",
            "els => els.map(e => ({w: Math.round(e.getBoundingClientRect().width)}))",
        )

        report = {
            "target": base,
            "main_width": round(main["width"]) if main else None,
            "card_count": len(cards),
            "duplicate_titles": dupes,
            "cards": cards,
            "system_facts": facts,
            "backend_rows": backend_rows,
        }
        with open("/tmp/console-inspect.json", "w") as fh:
            json.dump(report, fh, indent=2)
        page.screenshot(path="/tmp/console-full.png", full_page=True)
        page.screenshot(path="/tmp/console-top.png", clip={"x": 0, "y": 0, "width": wide, "height": 540})

        page.set_viewport_size({"width": 480, "height": 1000})
        page.wait_for_timeout(500)
        page.screenshot(path="/tmp/console-narrow.png", full_page=True)
        browser.close()

    print("\n" + json.dumps(report, indent=2))
    # Surface problems as assertions so the run is self-documenting (non-fatal info
    # is in the JSON/screenshots regardless).
    assert not dupes, f"duplicate cards rendered: {dupes}"
