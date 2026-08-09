"""The committed admin-console console.css must match a fresh Tailwind v4 build.

console.css is compiled from static/css/src/ by the pinned standalone Tailwind
binary (scripts/build_css.py). This gate catches a hand-edit of the committed
artifact or a stale commit after a source change. It auto-skips when the binary
is not installed (a verifier machine without `scripts/install_tailwind.py` run),
so it never blocks a non-authoring environment; CI installs the binary, so the
gate is live there. run_checks.py enforces the same check for the hooks.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_TAILWIND = _REPO / ".tools" / "tailwindcss"
_SOURCE = _REPO / "src" / "sddc" / "admin_console" / "static" / "css" / "src" / "console.css"


@pytest.mark.skipif(not _SOURCE.exists(), reason="no CSS source to build")
@pytest.mark.skipif(not _TAILWIND.exists(), reason="tailwind binary not installed (run scripts/install_tailwind.py)")
def test_committed_console_css_is_fresh() -> None:
    proc = subprocess.run(
        [sys.executable, str(_REPO / "scripts" / "build_css.py"), "--mode", "check"],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, f"console.css is stale; run scripts/build_css.py\n{proc.stderr}"
