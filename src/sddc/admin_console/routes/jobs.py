"""Job routes: list / status / live-log-tail for durable mutating jobs.

The substrate every control card uses: a card POSTs an action (which starts a
job elsewhere), then the UI polls ``/api/admin/jobs/{id}`` for the verdict and
streams ``/api/admin/jobs/{id}/log`` for live output. Tailing a job's log does
NOT kill it (it is a separate transient unit).
"""

from __future__ import annotations

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from sddc.admin_console import stream


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/jobs")
    async def _list(request: Request, _s=Depends(require)) -> JSONResponse:
        return JSONResponse({"jobs": [r.to_dict() for r in runner.list()]})

    @app.get("/api/admin/jobs/{job_id}")
    async def _status(job_id: str, request: Request, _s=Depends(require)) -> JSONResponse:
        rec = runner.status(job_id)
        if rec is None:
            return JSONResponse({"error": "unknown_job"}, status_code=404)
        return JSONResponse(rec.to_dict())

    @app.get("/api/admin/jobs/{job_id}/log")
    async def _log(job_id: str, request: Request, _s=Depends(require)) -> StreamingResponse:
        return StreamingResponse(
            stream.tail_job(runner, job_id),
            media_type="text/plain",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
