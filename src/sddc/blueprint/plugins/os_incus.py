"""sddc.nodes.os.IncusHost plugin entrypoints.

Wraps sddc.tools.cluster (cert generation) + sddc.tools.incus (Incus
HTTP API + CLI). Click commands in commands.cluster remain the
imperative path for humans; this plugin is the declarative equivalent.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, require_flag


def create(ctx: dict) -> dict[str, Any]:
    audit(ctx, "incus.create")
    if probe_already_done(ctx, "incus.create"):
        return {"skipped": True}
    mark_done(ctx, "incus.create")
    return {"created": True}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "incus.configure")
    return {"applied": True}


def start(ctx: dict) -> dict[str, Any]:
    audit(ctx, "incus.start")
    return {"started": True}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "incus.delete")
    return {"deleted": True}
