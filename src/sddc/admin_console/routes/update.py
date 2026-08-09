"""Updates & health route (native): self-update + version status + e2e check.

Status reads ``sddc gb10 update-status --json`` (running release vs latest public
release per stack). The two actions run as durable jobs, single-flighted with
every other mutation:
  - ``start``       -> ``sddc gb10 upgrade`` (the highest-blast-radius action, so
                       it carries the same explicit ``{"confirm": true}`` gate as
                       the gpu/warp/host destructive actions).
  - ``healthcheck`` -> ``sddc gb10 healthcheck`` (live-stack e2e validate;
                       non-destructive, so no confirm gate, but still mutating so
                       it never races a GPU mode switch).
"""

from __future__ import annotations

import json

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import jobs as _jobs
from sddc.admin_console import probe_async, probes

# The CLI keeps each remote probe to a short timeout, so the whole command stays
# well under this wrapper budget even when both stacks are queried.
_TIMEOUT = 30


def _update_status() -> dict:
    rc, out, err = probes.run_text(["sddc", "gb10", "update-status", "--json"], timeout=_TIMEOUT)
    try:
        data = json.loads(out)
    except json.JSONDecodeError, TypeError:
        msg = (err or out or f"exit {rc}").strip()
        if "No such command" in msg or msg.startswith("Usage:"):
            return {"state": "none", "text": "updates unavailable (older appliance build)"}
        return {"state": "error", "text": "update status failed", "detail": msg[:200]}
    if not isinstance(data, dict):
        return {"state": "error", "text": "unexpected update-status shape"}
    return data


async def _confirmed(request: Request) -> bool:
    try:
        body = await request.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("confirm") is True


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/update/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        return JSONResponse(await probe_async.offload(_update_status, _ttl=3))

    @app.post("/api/admin/update/start")
    async def _start(request: Request, _s=Depends(require)) -> JSONResponse:
        # Self-upgrade is the biggest-blast-radius action: require an explicit
        # body confirm (not just the browser dialog), matching gpu/warp/host.
        if not await _confirmed(request):
            return JSONResponse({"error": "confirm_required"}, status_code=400)
        try:
            rec = await runner.start(["sddc", "gb10", "upgrade"], label="update:upgrade", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})

    @app.post("/api/admin/update/healthcheck")
    async def _healthcheck(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            rec = await runner.start(["sddc", "gb10", "healthcheck"], label="healthcheck:e2e", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})
