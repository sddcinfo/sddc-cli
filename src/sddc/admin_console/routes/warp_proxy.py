"""WARP proxy route: reverse-proxy ``/api/admin/warp/*`` to the net daemon.

WARP egress is wgcf (kernel WireGuard, so it actually routes forwarded AP-client
traffic), driven by the meeting-scribe net daemon's ``admin_warp`` router. That
state (NetworkManager connection, WireGuard handshake, the captive-uplink gate)
lives in the net daemon and cannot move into this console. During the :4443
cutover the daemon exposes its admin routers on a loopback-only listener
(``127.0.0.1:4480``, no TLS); this route gates with the console's own auth, then
forwards the request there. Same trust model as ``wan_proxy``: the loopback bind
is the boundary on a single-tenant box, the daemon mints its own admin cookie,
and the console cookie is never forwarded.

This replaces the old native Zero Trust ``warp-cli`` route: the appliance no
longer runs that client.
"""

from __future__ import annotations

import os

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse, Response

from sddc.admin_console import probes

_DEFAULT_OPS_URL = "http://127.0.0.1:4480"

# WARP up/down/license run the gated CLI path (captive probe + nmcli + a fresh
# WireGuard handshake, or a wgcf license update), which the net daemon bounds at
# ~45s. The shared probes.READ_TIMEOUT (8s) is for status reads, far too short
# for those mutations, so use a generous read timeout here that covers the slow
# POSTs without tripping a false 502 while the daemon is still working.
_WARP_READ_TIMEOUT = 55.0


def _ops_base() -> str:
    # Reuse the WAN-ops target override: the net daemon serves wan + warp routers
    # on the same loopback listener.
    return os.environ.get("SDDC_ADMIN_WAN_OPS_URL", _DEFAULT_OPS_URL).rstrip("/")


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.api_route("/api/admin/warp/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def _proxy(path: str, request: Request, _s=Depends(require)):  # type: ignore[no-untyped-def]
        url = f"{_ops_base()}/api/admin/warp/{path}"
        body = await request.body()
        # Forward only the content-type; never the console cookie (the daemon's
        # admin realm is separate and it injects its own admin cookie).
        fwd_headers = {}
        ctype = request.headers.get("content-type")
        if ctype:
            fwd_headers["content-type"] = ctype
        timeout = httpx.Timeout(_WARP_READ_TIMEOUT, connect=probes.CONNECT_TIMEOUT)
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
                {"error": "warp_ops_unreachable", "detail": str(exc)[:200]},
                status_code=502,
            )
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )
