"""k3s topology route (read): the full cluster map for the k3s card.

Distinct from the control card's ``/api/admin/k3s/status`` (a one-line health
pill): this shells ``sddc k3s topology --json`` to return nodes, workloads,
services, and Helm releases for the rich visualization. kubectl + helm fan-out
can take a few seconds, so this carries a longer timeout and degrades to an
``error`` state instead of hanging or 500ing the card.
"""

from __future__ import annotations

import json
import subprocess

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import probe_async

_TOPOLOGY_TIMEOUT = 30


def _topology() -> dict:
    try:
        p = subprocess.run(
            ["sddc", "k3s", "topology", "--json"],
            capture_output=True,
            text=True,
            timeout=_TOPOLOGY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "error", "summary": f"topology read failed: {exc}"}
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or f"exit {p.returncode}").strip()
        return {"state": "error", "summary": detail[:300]}
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"state": "error", "summary": "unparseable topology output"}
    return data if isinstance(data, dict) else {"state": "error", "summary": "unexpected topology shape"}


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/k3s/topology")
    async def _topology_route(request: Request, _s=Depends(require)) -> JSONResponse:
        # kubectl + helm fan-out is slow; offload it and cache briefly.
        return JSONResponse(await probe_async.offload(_topology, _ttl=8))
