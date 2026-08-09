#!/usr/bin/env python
"""Smoke-check that a D2 diagram renders as an isolated <img> in a browser.

Renders a sample (or stdin) D2 diagram through ``repo_wiki.diagrams``, drops it
into a minimal HTML page, and screenshots it with Playwright - so we can confirm
the embed actually displays (not a black box) without a full wiki rebuild.

    python scripts/d2_check.py            # sample diagram
    python scripts/d2_check.py < my.d2    # from stdin
"""

from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from sddc.commands.repo_wiki import diagrams

_SAMPLE = (
    "cli: CLI Entrypoint\n"
    "cli -> auth: authenticate\n"
    "auth -> api: bearer token (OIDC)\n"
    "api: REST Client\n"
    "api -> store: read/write secrets\n"
)


def main() -> int:
    piped = "" if sys.stdin.isatty() else sys.stdin.read()
    src = piped.strip() or _SAMPLE
    body, ok, drop = diagrams.render(f"```d2\n{src}\n```\n")
    html = f"<!doctype html><html><body style='background:#ffffff;padding:24px'>{body}</body></html>"
    page_path = Path("/tmp/d2check.html")
    page_path.write_text(html, encoding="utf-8")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 900, "height": 700})
        page.goto(f"file://{page_path}", wait_until="networkidle")
        img = page.query_selector("figure.diagram img")
        box = img.bounding_box() if img else None
        page.screenshot(path="/tmp/d2check.png")
        browser.close()
    print(f"rendered={ok} dropped={drop} d2_available={diagrams.available()} img_box={box}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
