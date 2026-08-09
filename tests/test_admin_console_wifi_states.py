"""Browser regression for the mode-aware Wi-Fi cards (WAN + splat).

Thin pytest wrapper around scripts/admin_console_wifi_states.py: the real
console page renders against mocked /api/admin/{radio,wan/status,splat/status}
responses, covering ownership-first rendering, both transition directions,
incoherent-state warnings, and fail-open radio metadata. Auto-skips where a
Playwright chromium is not installed (e.g. GitHub runners), same spirit as the
gb10 marker in the sibling repos; it runs on the box and any dev machine with
browsers.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            browser.close()
    except Exception:
        return False
    return True


@pytest.mark.skipif(not _chromium_available(), reason="playwright chromium not installed")
def test_wifi_state_machine_scenarios() -> None:
    proc = subprocess.run(
        [sys.executable, str(_REPO / "scripts" / "admin_console_wifi_states.py")],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
