"""Provision routes (native): drive ``sddc gb10 serve`` (PXE-reimage a fresh GB10).

Shapes match what the ported ``admin-provision-card.js`` expects:

* ``GET status``  - adapts ``sddc gb10 serve status --json`` to the card's
  ``{up, lan_iface, staged_artifacts:{iso}}`` view.
* ``GET clients`` - ``sddc gb10 serve clients --json`` already returns
  ``{clients:[...]}`` from the provision-api; passed through.
* ``POST up|down|build-images`` - stream the CLI's merged output line by line
  and finish with a ``__SDDC_EXIT__ <rc>`` sentinel (the card reads this).
  Direct-streamed (a watched, operator-initiated reimage), matching the
  net-daemon's original behaviour and :func:`stream.stream_readonly`.
* ``GET events`` (SSE) - follow the dnsmasq log with a 15s heartbeat, a 30min
  lifetime cap, and SIGTERM of the child on client disconnect.
"""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from sddc.admin_console import probe_async, probes, stream

_STREAM_ACTIONS = {
    "up": ["sddc", "gb10", "serve", "up"],
    "down": ["sddc", "gb10", "serve", "down"],
    "build-images": ["sddc", "gb10", "serve", "build-images"],
}

# SSE bounds.
_SSE_HEARTBEAT_S = 15
_SSE_LIFETIME_S = 30 * 60


def _status_payload() -> dict | None:
    rc, out, _ = probes.run_text(["sddc", "gb10", "serve", "status", "--json"], timeout=15)
    if rc != 0:
        return None
    try:
        raw = json.loads(out)
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    artifacts = raw.get("artifacts") or {}
    iso = {} if artifacts.get("iso_staged") else None
    return {
        "up": bool(raw.get("up")),
        "lan_iface": (raw.get("lan") or {}).get("iface"),
        "staged_artifacts": {"iso": iso},
        "artifacts": artifacts,
    }


def _clients_payload() -> dict:
    rc, out, _ = probes.run_text(["sddc", "gb10", "serve", "clients", "--json"], timeout=12)
    if rc != 0:
        return {"clients": []}
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return {"clients": []}
    clients = data.get("clients") if isinstance(data, dict) else None
    return {"clients": clients if isinstance(clients, list) else []}


async def _sse_events():
    """Follow the dnsmasq log as SSE, with heartbeats and a lifetime cap."""
    proc = await asyncio.create_subprocess_exec(
        "sddc",
        "gb10",
        "serve",
        "logs",
        "dnsmasq",
        "-f",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    started = time.monotonic()
    try:
        yield ": connected\n\n"
        while True:
            if time.monotonic() - started > _SSE_LIFETIME_S:
                yield "event: error\ndata: stream lifetime exceeded; reopen to continue\n\n"
                break
            assert proc.stdout is not None
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=_SSE_HEARTBEAT_S)
            except TimeoutError:
                yield ": heartbeat\n\n"
                continue
            if not line:  # the log command exited (e.g. server down)
                yield "event: error\ndata: log stream ended\n\n"
                break
            text = line.decode(errors="replace").rstrip("\n")
            yield f"data: {text}\n\n"
    except asyncio.CancelledError:
        await stream._terminate(proc)
        raise
    finally:
        await stream._terminate(proc)


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/provision/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        payload = await probe_async.offload(_status_payload, _ttl=3, _cache_ok=lambda r: r is not None)
        if payload is None:
            return JSONResponse({"error": "backend_unavailable"}, status_code=502)
        return JSONResponse(payload)

    @app.get("/api/admin/provision/clients")
    async def _clients(request: Request, _s=Depends(require)) -> JSONResponse:
        return JSONResponse(await probe_async.offload(_clients_payload, _ttl=3))

    @app.post("/api/admin/provision/{action}")
    async def _action(action: str, request: Request, _s=Depends(require)):  # type: ignore[no-untyped-def]
        argv = _STREAM_ACTIONS.get(action)
        if argv is None:
            return JSONResponse({"error": "unknown_action"}, status_code=404)
        return StreamingResponse(
            stream.stream_readonly(argv),
            media_type="text/plain",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/admin/provision/events")
    async def _events(request: Request, _s=Depends(require)) -> StreamingResponse:
        return StreamingResponse(
            _sse_events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )
