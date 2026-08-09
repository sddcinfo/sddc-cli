"""Versions & Requirements route (native): the minimum-version posture card.

Status reads ``sddc gb10 versions --json`` (which delegates to meeting-scribe, the
single source of truth) and renders required-vs-actual. Each failing remediable
component gets a one-click fix that runs ``sddc gb10 remediate --component <slug>``
as a durable job, so the operator can repair the box from the dashboard.
"""

from __future__ import annotations

import json

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import jobs as _jobs
from sddc.admin_console import probe_async, probes

_TIMEOUT = 30


def _versions_status() -> dict:
    # `versions` exits nonzero when a requirement is unmet, but still prints the
    # full JSON, so parse regardless of the exit code.
    rc, out, err = probes.run_text(["sddc", "gb10", "versions", "--json"], timeout=_TIMEOUT)
    try:
        data = json.loads(out)
    except json.JSONDecodeError, TypeError:
        msg = (err or out or f"exit {rc}").strip()
        if "No such command" in msg or msg.startswith("Usage:"):
            return {"state": "none", "text": "versions unavailable (older appliance build)"}
        return {"state": "error", "text": "versions check failed", "detail": msg[:200]}
    if not isinstance(data, dict):
        return {"state": "error", "text": "unexpected versions shape"}
    data["text"] = data.get("summary", "")
    return data


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/versions/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        return JSONResponse(await probe_async.offload(_versions_status, _ttl=3))

    @app.post("/api/admin/versions/remediate")
    async def _remediate(request: Request, _s=Depends(require)) -> JSONResponse:
        # The component slug travels in the BODY (not the path): HF model slugs
        # are slash-free by design, but keeping it in the body avoids any path
        # encoding question and matches the durable-job action shape.
        try:
            body = await request.json()
        except Exception:
            body = {}
        component = body.get("component") if isinstance(body, dict) else None
        if not component or not isinstance(component, str) or "/" in component:
            return JSONResponse({"error": "bad_component"}, status_code=400)
        argv = ["sddc", "gb10", "remediate", "--component", component]
        try:
            rec = await runner.start(argv, label=f"remediate:{component}", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})
