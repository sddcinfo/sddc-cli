"""Host-profile route: tells the frontend which cards apply to this box.

Presentation only. The authoritative server-side enforcement is the host_gate
middleware (a gb10-only route 403s on a non-gb10 host regardless of this
answer); this endpoint just lets app.js hide the cards it should not render, so
a linux-server console does not show dead appliance controls.
"""

from __future__ import annotations

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import host_gate


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/host-profile")
    async def _host_profile(request: Request, _s=Depends(require)) -> JSONResponse:
        profile = host_gate.console_profile()
        return JSONResponse(
            {
                "profile": profile,
                "is_gb10": host_gate.is_gb10_host(),
                "gb10_only_prefixes": list(host_gate.GB10_ONLY_PREFIXES),
            }
        )
