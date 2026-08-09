"""WAN proxy route: reverse-proxy ``/api/admin/wan/*`` to the net daemon.

The WAN / Wi-Fi / captive-portal machinery is the meeting-scribe net daemon's
running state (STA/AP/wpa_supplicant/portal creds) and cannot move out of it.
During the :4443 cutover the daemon exposes its ``admin_wan`` router on a
loopback-only listener (``127.0.0.1:4480``, no TLS); this route gates with the
console's own auth, then forwards the request there. No token: the loopback bind
is the trust boundary on a single-tenant box, and the daemon mints its own admin
cookie for the router. The console cookie is NOT forwarded (different realm).
"""

from __future__ import annotations

import os

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response

from sddc.admin_console import probes

_DEFAULT_OPS_URL = "http://127.0.0.1:4480"


def _ops_base() -> str:
    return os.environ.get("SDDC_ADMIN_WAN_OPS_URL", _DEFAULT_OPS_URL).rstrip("/")


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.api_route("/api/admin/wan/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def _proxy(path: str, request: Request, _s=Depends(require)):  # type: ignore[no-untyped-def]
        url = f"{_ops_base()}/api/admin/wan/{path}"
        body = await request.body()
        # Forward only the content-type; never the console cookie (the daemon's
        # WAN realm is separate and it injects its own admin cookie).
        fwd_headers = {}
        ctype = request.headers.get("content-type")
        if ctype:
            fwd_headers["content-type"] = ctype
        timeout = httpx.Timeout(probes.READ_TIMEOUT, connect=probes.CONNECT_TIMEOUT)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(
                    request.method,
                    url,
                    params=request.query_params,
                    content=body,
                    headers=fwd_headers,
                )
        except httpx.HTTPError as exc:
            return JSONResponse(
                {"error": "wan_ops_unreachable", "detail": str(exc)[:200]},
                status_code=502,
            )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
