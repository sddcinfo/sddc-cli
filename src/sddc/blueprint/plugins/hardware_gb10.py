"""sddc.nodes.hardware.GB10 plugin entrypoints.

GB10 has no BMC - we drive it via SSH using sddc.tools.gb10.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop
from sddc.tools.gb10 import run_remote


def create(ctx: dict) -> dict[str, Any]:
    host = prop(ctx, "bmc_address") or prop(ctx, "host")
    user = prop(ctx, "ssh_user")
    key = prop(ctx, "ssh_key")
    if not (host and user and key):
        raise OperationError("GB10 plugin requires host + ssh_user + ssh_key", code="missing-input")
    audit(ctx, "gb10.create", {"host": host})
    if probe_already_done(ctx, "gb10.create"):
        return {"skipped": True}
    rc, out, err = run_remote(host, user, key, "uname -m && nvidia-smi -L | head -1", check=False, timeout=30)
    if rc != 0:
        raise OperationError(f"GB10 reachability check failed: {err}", code="unreachable")
    mark_done(ctx, "gb10.create")
    return {"host": host, "uname": out.splitlines()[0] if out else ""}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gb10.configure")
    return {"applied": True}


def power_on(ctx: dict) -> dict[str, Any]:
    # GB10 has no BMC power-on; assume host is already up.
    audit(ctx, "gb10.power_on")
    return {"skipped": "GB10 has no remote power; host must be up"}


def delete(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gb10.delete")
    return {"deleted": True}
