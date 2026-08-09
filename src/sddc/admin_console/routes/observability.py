"""Observability route (native): fold ``sddc security alerts`` into a card.

Aggregates open Dependabot / code-scanning / secret-scanning alerts across the
public repos and tallies them by severity. This is a network read (GitHub API),
so it carries a longer timeout and degrades to an ``error`` state on failure
instead of hanging the card.
"""

from __future__ import annotations

import json

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import probe_async, probes

# GitHub aggregation can be slow; allow more than the default read budget.
_ALERTS_TIMEOUT = 30


def _security_status() -> dict:
    # --no-exit-code so a nonzero "alerts exist" exit is not read as failure.
    rc, out, err = probes.run_text(
        ["sddc", "security", "alerts", "--json", "--no-exit-code"],
        timeout=_ALERTS_TIMEOUT,
    )
    if rc != 0:
        msg = (err or out or f"exit {rc}").strip()
        # The `security` command is not published to the appliance sddc-cli; show
        # a tidy "unavailable" rather than the raw CLI usage dump.
        if "No such command" in msg or msg.startswith("Usage:"):
            return {"state": "none", "text": "alerts unavailable (not on this appliance)"}
        return {"state": "error", "detail": msg[:200], "text": "alerts check failed"}
    try:
        findings = json.loads(out)
    except json.JSONDecodeError:
        return {"state": "error", "detail": "unparseable alerts output"}
    if not isinstance(findings, list):
        return {"state": "error", "detail": "unexpected alerts shape"}

    by_sev: dict[str, int] = {}
    for f in findings:
        sev = str(f.get("severity", "unknown"))
        by_sev[sev] = by_sev.get(sev, 0) + 1
    total = len(findings)
    if by_sev.get("critical") or by_sev.get("high"):
        state = "error"
    elif total:
        state = "warn"
    else:
        state = "ok"
    text = (
        "no open alerts" if not total else f"{total} open: " + ", ".join(f"{n} {s}" for s, n in sorted(by_sev.items()))
    )
    return {"state": state, "total": total, "by_severity": by_sev, "text": text}


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/security/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        # Network read (GitHub); cache a bit longer so refreshes don't re-pay it.
        return JSONResponse(await probe_async.offload(_security_status, _ttl=15))
