"""Client metrics beacon: log the accessing browser's screen + viewport.

The console is reached from whatever machine the operator happens to be on, and
the server has no other way to know that device's screen size (HTTP carries no
resolution). app.js POSTs ``screen``/``innerWidth``/``devicePixelRatio`` here on
load and on resize; this logs one line to the journal so the grid breakpoints
can be tuned to the resolution actually in use, not a guess. Fire-and-forget,
signed-in only, nothing stored.
"""

from __future__ import annotations

import logging

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

_log = logging.getLogger("sddc.admin_console.client")


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.post("/api/admin/client-metrics")
    async def _metrics(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        ip = request.client.host if request.client else "?"
        _log.warning(
            "client-metrics ip=%s screen=%sx%s viewport=%sx%s dpr=%s ua=%r",
            ip,
            body.get("screen_w"),
            body.get("screen_h"),
            body.get("inner_w"),
            body.get("inner_h"),
            body.get("dpr"),
            str(body.get("ua", ""))[:160],
        )
        return JSONResponse({"ok": True})
