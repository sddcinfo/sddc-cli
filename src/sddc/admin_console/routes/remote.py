"""Remote-support console routes.

Support side (every box): turn support on/off and read session status. Enable
returns the 6-digit PIN, shown once on the card for the on-site user to read to
the admin. These are quick privileged ops (not long jobs): they go straight to
the root-owned ctl via the narrow sudo rule, so the PIN can be returned inline.

Admin side (role=admin only): the device registry, so the admin can see which
boxes are currently calling in. PINs are never logged; the enable response is the
only place the PIN appears.
"""

from __future__ import annotations

import json
import subprocess

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import probe_async
from sddc.remote import admin as _admin
from sddc.remote import paths as _paths


def _ctl(args: list[str]) -> tuple[int, str, str]:
    """Run the root ctl (in-process if root, else via the narrow sudo rule).

    Returns (rc, stdout, stderr): stderr carries the ctl's customer-facing
    refusal/failure reasons, which the card shows verbatim.
    """
    if _paths.TEST_MODE:
        import contextlib
        import io

        from sddc.remote import ctl_impl

        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = ctl_impl.main(args)
        return rc, buf.getvalue().strip(), err.getvalue().strip()
    if not _paths.CTL_BIN.exists():
        return 3, "", "remote support is not installed on this device yet - re-run bootstrap.sh, then try again"
    proc = subprocess.run(["sudo", "-n", str(_paths.CTL_BIN), *args], text=True, capture_output=True)
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _role() -> str | None:
    rolefile = _admin.ADMIN_DIR / "role"
    if rolefile.exists():
        return rolefile.read_text().strip()
    if _paths.ROLE_FILE.exists():
        return _paths.ROLE_FILE.read_text().strip()
    return None


def _devices() -> tuple[list[dict], str | None]:
    """Device registry + a diagnostic reason (admin box only; needs CF creds).

    Returns ``(devices, error)``. ``error`` distinguishes "no creds configured"
    from a real CF API error from a genuinely-empty registry, so the card can
    show WHY the list is empty instead of a misleading "no devices".
    """
    try:
        from sddc.cloudflare import AccessManager, get_client
    except Exception:
        return [], "cf_client_unavailable"
    try:
        client = get_client()
    except Exception:
        return [], "no_credentials"
    try:
        return _admin.list_boxes(AccessManager(client)), None
    except Exception as exc:
        return [], f"cf_error: {str(exc)[:160]}"


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    @app.get("/api/admin/remote/status")
    async def _status(request: Request, _s=Depends(require)) -> JSONResponse:
        # Offload the ctl + registry reads so a slow one never blocks the loop.
        # No cache: this is a live security toggle (support on/off) + device
        # registry, so staleness here is worse than the shell-out cost.
        rc, out, _err = await probe_async.offload(_ctl, ["status"])
        try:
            sess = json.loads(out) if out else {"active": False}
        except json.JSONDecodeError:
            sess = {"active": False}
        role = _role()
        body = {"support": sess, "role": role}
        if role == "admin":
            devices, error = await probe_async.offload(_devices)
            body["devices"] = devices
            body["devices_error"] = error
        return JSONResponse(body)

    @app.post("/api/admin/remote/enable")
    async def _enable(request: Request, _s=Depends(require)) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        ttl = str(int(payload.get("ttl", 14400)))  # default 4 h
        # The verified enable blocks while the tunnel dials (up to ~1 min):
        # run it off the event loop so the console stays responsive.
        import asyncio

        loop = asyncio.get_running_loop()
        rc, out, err = await loop.run_in_executor(None, _ctl, ["enable", ttl])
        if rc != 0:
            kind = {3: "not_enrolled", 4: "tunnel_failed"}.get(rc, "enable_failed")
            detail = err or "remote support could not be enabled"
            return JSONResponse(
                {"error": kind, "detail": detail}, status_code=502 if rc == 4 else 409 if rc == 3 else 500
            )
        pin = out.strip().splitlines()[-1] if out else ""
        return JSONResponse({"enabled": True, "pin": pin})

    @app.post("/api/admin/remote/disable")
    async def _disable(request: Request, _s=Depends(require)) -> JSONResponse:
        await probe_async.offload(_ctl, ["disable"])
        return JSONResponse({"disabled": True})

    @app.post("/api/admin/remote/connect-command")
    async def _connect_command(request: Request, _s=Depends(require)) -> JSONResponse:
        """Admin side: given a device tag (+ the PIN the user read out), return the
        exact command to run to open the support session."""
        if _role() != "admin":
            return JSONResponse({"error": "not_admin"}, status_code=403)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        tag = (payload.get("tag") or "").strip()
        pin = (payload.get("pin") or "").strip()
        if not tag:
            return JSONResponse({"error": "tag_required"}, status_code=400)
        from sddc.remote import enroll

        return JSONResponse(
            {
                "tag": tag,
                "hostname": enroll.target_hostname(tag),
                "command": f"sddc remote admin connect {tag}",
                "pin": pin,
                "note": "Run this in a terminal on the admin box; enter the PIN when the box prompts.",
            }
        )
