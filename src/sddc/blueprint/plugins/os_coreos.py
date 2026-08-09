"""sddc.nodes.os.CoreOSNode plugin entrypoints (Stack B / OKD).

Ignition rendering + coreos-installer dispatch. Live install requires
lab-tier hardware and --confirm-reimage.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, prop, require_flag


def create(ctx: dict) -> dict[str, Any]:
    role = prop(ctx, "role")
    if role not in {"controlplane", "worker"}:
        raise OperationError(f"invalid role: {role!r}", code="bad-property")
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "coreos.create", {"role": role})
    mark_done(ctx, f"coreos.{role}.create")
    return {"role": role}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "coreos.configure")
    return {"applied": True}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "coreos.delete")
    return {"deleted": True}
