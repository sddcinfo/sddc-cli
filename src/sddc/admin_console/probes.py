"""Bounded read-only probes for the native status cards.

Status reads must never hang the card: subprocess probes carry a short timeout
and HTTP probes a ~3s connect / ~8s read budget. On any failure the caller
returns a ``{"state": "error", "detail": ...}`` payload rather than raising, so a
flaky uplink or a down backend degrades to a red pill instead of a spinner.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx

# Status-read timeout budgets (seconds).
READ_TIMEOUT = 8
CONNECT_TIMEOUT = 3


def sddc_bin() -> str:
    """The ``sddc`` that matches THIS running console.

    Subprocess probes/jobs must invoke the SAME sddc the console imports, not a
    stale ``sddc`` that happens to come first on PATH (the box can carry a public
    v2.0.0 venv on PATH while the console runs the current dev overlay -- that
    skew is why a freshly-deployed console's `healthcheck`/`update-status` jobs
    errored with "No such command"). The console's own interpreter-adjacent
    ``sddc`` is always the right one; fall back to bare ``sddc`` if absent.
    """
    cand = Path(sys.executable).parent / "sddc"
    return str(cand) if cand.exists() else "sddc"


def resolve_sddc(argv: list[str]) -> list[str]:
    """Rewrite a leading bare ``sddc`` to the console's own resolved binary."""
    if argv and argv[0] == "sddc":
        return [sddc_bin(), *argv[1:]]
    return argv


async def http_probe(url: str, *, verify: bool = True) -> httpx.Response:
    """GET ``url`` under the status-read timeout budget.

    Raises ``httpx.HTTPError`` on connect/TLS/timeout failure; the caller maps
    that to a ``down``/``error`` payload. A single seam so the native HTTP cards
    (system, ppt) are testable without a live server.
    """
    timeout = httpx.Timeout(READ_TIMEOUT, connect=CONNECT_TIMEOUT)
    async with httpx.AsyncClient(timeout=timeout, verify=verify) as client:
        return await client.get(url)


def run_text(argv: list[str], *, timeout: int = READ_TIMEOUT) -> tuple[int, str, str]:
    """Run a command, returning ``(rc, stdout, stderr)``; rc 124 on timeout/OS error."""
    argv = resolve_sddc(argv)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as exc:
        return 127, "", str(exc)[:200]
    return p.returncode, p.stdout or "", p.stderr or ""


def parse_kv(text: str) -> dict[str, str]:
    """Parse ``key=value`` lines (e.g. the Cloudflare trace body)."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out
