"""GPU-mode card routes: the marquee control for the GB10's GPU mode.

The mode set is owned by `sddc k3s mode` (a declarative list); this route reads
`sddc k3s mode --json` and drives switches with `sddc k3s mode <name> --yes`, so
adding or renaming a mode needs NO change here or in the card JS. Switches run as
durable mutating jobs that survive a console restart and are single-flighted
against the other GPU/k3s/host mutations. `repair` re-asserts the autosre latch.
"""

from __future__ import annotations

import re

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import jobs as _jobs
from sddc.admin_console import probe_async
from sddc.admin_console.cli_exec import CliError

# A mode name from the model is a short slug; validate before shelling out.
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/gpu/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            model = await probe_async.run_json(["sddc", "k3s", "mode", "--json"], ttl=3)
        except CliError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)
        return JSONResponse(model)

    @app.post("/api/admin/gpu/mode")
    async def _set_mode(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not _NAME_RE.match(name):
            return JSONResponse({"error": "invalid_mode"}, status_code=400)
        # Switching pauses the other GPU work, so require an explicit confirm on top
        # of the auth + CSRF gate.
        if not (isinstance(body, dict) and body.get("confirm") is True):
            return JSONResponse({"error": "confirm_required"}, status_code=400)
        try:
            rec = await runner.start(["sddc", "k3s", "mode", name, "--yes"], label=f"gpu:mode:{name}", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})

    @app.post("/api/admin/gpu/repair")
    async def _repair(request: Request, _s=Depends(require)) -> JSONResponse:
        # Re-assert the durable autosre latch (safe recovery; no confirm needed).
        try:
            rec = await runner.start(["autosre", "dedicated", "reconcile"], label="gpu:repair", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})
