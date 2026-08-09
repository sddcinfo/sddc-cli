"""Generic control-card routes: status (read) + actions (durable jobs).

Many subsystems follow the same shape as the GPU card: a text/JSON status line
and a few mutating actions. This registers a uniform pair of endpoints per
subsystem so adding a card is one registry entry, not a new module.

Status reads shell out (text for now, until each CLI grows ``--json``). Actions
run through the durable job runner, single-flighted with every other mutation.
"""

from __future__ import annotations

import json
import subprocess

from fastapi import Depends, Request
from fastapi.responses import JSONResponse

from sddc.admin_console import jobs as _jobs
from sddc.admin_console import probe_async
from sddc.admin_console.routes import radio as _radio


def _ap_up_allowed() -> tuple[bool, str]:
    """The splat field AP may only be raised while splat owns the radio.

    Server-side boundary, not a UI nicety: an authenticated POST (stale page,
    script) outside splat mode would otherwise take the Dell Meeting AP down
    mid-demo (single radio). The tmpfs claim marker is the same signal the
    scribe/splat units condition on.
    """
    if _radio.splat_owns_radio():
        return True, ""
    return False, (
        f"the {_radio.scribe_ssid()} AP owns the radio; activate splat mode first "
        "(the mode switch coordinates the radio handoff)."
    )


def _field_ap_connection_active() -> bool:
    """True when the splatfarm-field NM connection is actually up.

    Covers the claimless mismatch: a reboot clears the tmpfs claim marker but
    etcd/NM state can leave the field AP raised. AP down must be able to clean
    that up. Fail-closed on any nmcli error (the claim marker then remains the
    only allow signal).
    """
    try:
        p = subprocess.run(
            ["nmcli", "-t", "-f", "NAME", "connection", "show", "--active"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    if p.returncode != 0:
        return False
    return any(line.strip() == "splatfarm-field" for line in p.stdout.splitlines())


def _ap_down_allowed() -> tuple[bool, str]:
    if _radio.splat_owns_radio() or _field_ap_connection_active():
        return True, ""
    return False, "the splat field AP is not up (nothing to take down)."


# name -> {label, status argv, json (parse status as a {state,text,...} object),
#          actions{name: argv}, destructive{names},
#          preconditions{name: () -> (allowed, detail)} checked before the job}
SUBSYSTEMS: dict[str, dict] = {
    "k3s": {
        "label": "k3s cluster",
        "status": ["sddc", "k3s", "status", "--json"],
        "json": True,
        "actions": {
            "enable": ["sddc", "k3s", "enable"],
            "disable": ["sddc", "k3s", "disable"],
            "deploy": ["sddc", "k3s", "deploy"],
        },
        "destructive": {"disable", "deploy"},
    },
    "imagegen": {
        "label": "Image generation (SwarmUI)",
        "status": ["sddc", "imagegen", "status", "--json"],
        "json": True,
        "actions": {
            "up": ["sddc", "imagegen", "up"],
            "down": ["sddc", "imagegen", "down"],
        },
        "destructive": {"up", "down"},
    },
    "host": {
        "label": "Host firmware + packages",
        "status": ["sddc", "gb10", "compliance"],
        "actions": {
            "firmware-apply": ["sddc", "gb10", "firmware", "apply"],
            "apt-ensure": ["sddc", "gb10", "apt", "ensure", "--apply"],
            "upgrade": ["sddc", "gb10", "upgrade"],
        },
        "destructive": {"firmware-apply", "apt-ensure", "upgrade"},
    },
    "splat": {
        # The autonomous field-capture stack (dedicated AP + mDNS + splat GPU mode +
        # pod). `mode-splat`/`mode-scribe` flip the single MT7925 radio (mutually
        # exclusive: switching to splat takes the meeting-scribe AP down), so both
        # are destructive. `mode-scribe` restores the normal `coder` mode (shared
        # GPU + transcription). `ap-up`/`ap-down` toggle only our AP.
        "label": "Splat field capture",
        "status": ["sddc", "splatfarm", "field-status", "--json"],
        "json": True,
        "actions": {
            "mode-splat": ["sddc", "k3s", "mode", "splat", "--yes"],
            "mode-scribe": ["sddc", "k3s", "mode", "coder", "--yes"],
            "ap-up": ["sddc", "splatfarm", "ap", "up"],
            "ap-down": ["sddc", "splatfarm", "ap", "down"],
        },
        "destructive": {"mode-splat", "mode-scribe", "ap-up", "ap-down"},
        # The AP toggles flip the SINGLE radio, so they are only valid while
        # splat owns it; mode-splat/mode-scribe are the sanctioned transitions
        # and stay unguarded.
        "preconditions": {"ap-up": _ap_up_allowed, "ap-down": _ap_down_allowed},
    },
}


def _status_text(argv: list[str]) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=25, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"error: {exc}"
    out = (p.stdout or "").strip()
    return out or (p.stderr or "").strip() or f"exit {p.returncode}"


def _status_payload(cfg: dict) -> dict:
    """Status as a ``{state, text, ...}`` object.

    For ``--json`` subsystems, parse the CLI's structured output (so the pill
    reflects real health); on any failure fall back to a text payload with an
    ``error`` state, never hanging or 500ing the card.
    """
    if not cfg.get("json"):
        return {"text": _status_text(cfg["status"])}
    try:
        p = subprocess.run(cfg["status"], capture_output=True, text=True, timeout=25, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": "error", "text": f"error: {exc}"}
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or f"exit {p.returncode}").strip()
        return {"state": "error", "text": detail}
    try:
        data = json.loads(p.stdout)
    except json.JSONDecodeError:
        return {"state": "error", "text": (p.stdout or "").strip() or "unparseable status"}
    return data if isinstance(data, dict) else {"state": "error", "text": "unexpected status"}


def register(app, require, runner) -> None:  # type: ignore[no-untyped-def]
    for name, cfg in SUBSYSTEMS.items():
        _register_one(app, require, runner, name, cfg)


def _register_one(app, require, runner, name: str, cfg: dict) -> None:  # type: ignore[no-untyped-def]
    @app.get(f"/api/admin/{name}/status")
    async def _status(request: Request, _s=Depends(require), _cfg=cfg, _name=name) -> JSONResponse:
        # cfg is an unhashable dict, so pin an explicit hashable cache key.
        return JSONResponse(await probe_async.offload(_status_payload, _cfg, _ttl=3, _key=("control:status", _name)))

    @app.post(f"/api/admin/{name}/{{action}}")
    async def _action(action: str, request: Request, _s=Depends(require), _name=name, _cfg=cfg) -> JSONResponse:
        argv = _cfg["actions"].get(action)
        if argv is None:
            return JSONResponse({"error": "unknown_action"}, status_code=404)
        if action in _cfg.get("destructive", set()):
            try:
                body = await request.json()
            except Exception:
                body = {}
            if not (isinstance(body, dict) and body.get("confirm") is True):
                return JSONResponse({"error": "confirm_required"}, status_code=400)
        precondition = _cfg.get("preconditions", {}).get(action)
        if precondition is not None:
            allowed, detail = precondition()
            if not allowed:
                return JSONResponse({"error": "precondition_failed", "detail": detail}, status_code=409)
        try:
            rec = await runner.start(argv, label=f"{_name}:{action}", mutating=True)
        except _jobs.JobBusy as busy:
            return JSONResponse({"error": "busy", "running_job": busy.job_id}, status_code=409)
        except _jobs.JobLaunchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        return JSONResponse({"job_id": rec.id, "status": rec.status})
