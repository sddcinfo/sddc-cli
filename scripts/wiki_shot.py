#!/usr/bin/env python
"""Screenshot + measure a Starlight wiki page, to tune the layout empirically.

Usage:
    python scripts/wiki_shot.py <url> [out.png] [viewport_width]

Prints the bounding boxes of the key Starlight layout elements (left sidebar,
main content pane, markdown column, right TOC) as JSON and writes a screenshot,
so layout CSS can be optimized against real measurements rather than guesswork.
"""

from __future__ import annotations

import json
import sys

from playwright.sync_api import sync_playwright

_SELECTORS = [
    "div.sidebar-pane",
    "nav.sidebar",
    ".main-pane",
    ".sl-markdown-content",
    ".content-panel",
    ".right-sidebar-container",
    ".right-sidebar",
    "header.header",
]


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:4321/dapcli/01-architecture/"
    out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/wiki.png"
    width = int(sys.argv[3]) if len(sys.argv) > 3 else 1920
    hover = "hover" in sys.argv[4:]
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": 1080})
        page.goto(url, wait_until="networkidle")
        boxes = {}
        for sel in _SELECTORS:
            el = page.query_selector(sel)
            boxes[sel] = el.bounding_box() if el else None
        if hover:
            chip = page.query_selector("sup.cite[data-ref]")
            if chip:
                chip.scroll_into_view_if_needed()
                chip.hover()
                page.wait_for_timeout(400)
                pop = page.query_selector(".cite-pop:not([hidden])")
                boxes["_popover_visible"] = pop.bounding_box() if pop else None
        nav = page.eval_on_selector_all(
            "nav.sidebar a, nav.sidebar summary",
            "els => els.map(e => ({t: e.innerText.trim(), href: e.getAttribute('href')||''}))",
        )
        boxes["_sidebar"] = nav
        # Diagram check: count rendered D2 SVGs + report the first one's box, so we
        # can confirm the inline SVG actually renders (non-zero size) in-browser.
        diagrams = page.eval_on_selector_all(
            "figure.diagram svg",
            "els => els.map(e => { const r = e.getBoundingClientRect(); return {w: r.width, h: r.height}; })",
        )
        boxes["_diagrams"] = diagrams
        if "diagram" in sys.argv[4:]:
            fig = page.query_selector("figure.diagram")
            if fig:
                fig.scroll_into_view_if_needed()
                fig.screenshot(path=out)
            else:
                page.screenshot(path=out, full_page=False)
        else:
            page.screenshot(path=out, full_page=False)
        browser.close()
    boxes["_viewport_width"] = width
    print(json.dumps(boxes, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
