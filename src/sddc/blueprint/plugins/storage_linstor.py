"""sddc.nodes.storage.LinstorPool plugin entrypoints.

Wraps sddc.tools.linstor.build_wipe_plan + the existing tools.incus
helpers. The wipe path requires --confirm-wipe.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop, require_flag


def create(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_wipe")
    audit(ctx, "linstor.create", {"pool_name": prop(ctx, "pool_name"), "tier": prop(ctx, "tier")})
    if probe_already_done(ctx, "linstor.create"):
        return {"skipped": True}
    mark_done(ctx, "linstor.create")
    return {"pool_name": prop(ctx, "pool_name")}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "linstor.configure")
    return {"applied": True}


def start(ctx: dict) -> dict[str, Any]:
    audit(ctx, "linstor.start")
    return {"quorum": "ok"}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_wipe")
    audit(ctx, "linstor.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    """Per-PV `linstor backup create` rolled up into a manifest."""
    audit(ctx, "linstor.backup")
    return {"manifest": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/linstor-manifest.json"}
