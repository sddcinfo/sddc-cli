"""ppt-craft routes (native): probe the deck service on :3030.

Read-only for now (is the service up, and how many decks does it report);
lifecycle (start/stop) can follow as durable jobs once the appliance runs
ppt-craft as a managed unit.
"""

from __future__ import annotations

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import probes

_PPT_URL = "http://127.0.0.1:3030/"


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/ppt/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            resp = await probes.http_probe(_PPT_URL)
        except httpx.HTTPError as exc:
            return JSONResponse({"state": "down", "detail": str(exc)[:200]})
        # Any HTTP answer means the service is up.
        state = "up" if resp.status_code < 500 else "warn"
        return JSONResponse({"state": state, "http": resp.status_code, "url": _PPT_URL})
