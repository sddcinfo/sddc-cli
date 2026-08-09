"""System-status route (native): probe the main meeting-scribe service on :443.

The console and the main app are separate processes. This probes the main app's
``/api/status`` (self-signed TLS, so verification is off) and reports whether it
is reachable. A connect/TLS/timeout failure is reported as ``down`` with detail
(never a silent warm-up mask); a 503 is the one case mapped to ``warming``.

The main app's rich status (per-backend health, recording state) is auth-gated
behind its own session realm, which this console does not share. When the probe
gets an auth-gated answer the service is still proven up, so it reports
``reachable`` with a note; if a future unauth status surface exposes ``backends``
they are passed straight through to the card.
"""

from __future__ import annotations

import httpx
from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import probes

_STATUS_URL = "https://127.0.0.1/api/status"


async def _system_status() -> dict:
    try:
        resp = await probes.http_probe(_STATUS_URL, verify=False)
    except httpx.HTTPError as exc:
        return {"main": "down", "state": "down", "detail": str(exc)[:200], "backends": {}, "warp_degraded": False}

    if resp.status_code == 503:
        return {
            "main": "warming",
            "state": "warn",
            "detail": "main service warming up",
            "backends": {},
            "warp_degraded": False,
        }

    try:
        data = resp.json()
    except ValueError:
        data = None

    # The aidp console's auth middleware answers this unauthenticated probe
    # with exactly 401 {"detail": "unauthorized"}: that IS a healthy,
    # correctly-configured console serving :443 in aidp mode.
    if resp.status_code == 401 and isinstance(data, dict) and data.get("detail") == "unauthorized":
        return {
            "main": "reachable",
            "state": "ok",
            "detail": "console up (auth-gated)",
            "backends": {},
            "warp_degraded": False,
        }

    # Any other non-success answer proves only that SOMETHING holds :443, not
    # that a healthy app is serving (a Go 404 page or a 500 must not read as
    # "reachable": that masked the traefik port-theft class of failure).
    if resp.status_code >= 400:
        return {
            "main": "down",
            "state": "down",
            "detail": f"HTTP {resp.status_code} from :443",
            "backends": {},
            "warp_degraded": False,
        }

    if isinstance(data, dict) and "backends" in data:
        # A real (unauth-readable) status surface: pass detail through.
        return {
            "main": data.get("main", "reachable"),
            "state": "ok",
            "backends": data.get("backends", {}),
            "meeting": data.get("meeting"),
            "warp_degraded": bool(data.get("warp_degraded")),
        }

    detail = "main app up (status detail is auth-gated)"
    if isinstance(data, dict) and data.get("error") == "auth_required":
        detail = "main app up (sign in to the main app for detail)"
    return {"main": "reachable", "state": "ok", "detail": detail, "backends": {}, "warp_degraded": False}


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/system/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        return JSONResponse(await _system_status())
