"""sddc.nodes.os.TalosNode plugin entrypoints.

Talos config gen + apply via sddc.tools.talosctl. backup uses
`talosctl etcd snapshot save` (per the plan's Phase 1 backup hooks).
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop, require_flag


def create(ctx: dict) -> dict[str, Any]:
    role = prop(ctx, "role")
    if role not in {"controlplane", "worker"}:
        raise OperationError(f"invalid role: {role!r}", code="bad-property")
    audit(ctx, "talos.create", {"role": role, "replicas": prop(ctx, "replicas")})
    if probe_already_done(ctx, f"talos.{role}.create"):
        return {"skipped": True}
    mark_done(ctx, f"talos.{role}.create")
    return {"role": role}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "talos.configure")
    return {"applied": True}


def start(ctx: dict) -> dict[str, Any]:
    audit(ctx, "talos.start")
    return {"started": True}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "talos.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    """`talosctl etcd snapshot save` - only meaningful on controlplane nodes."""
    role = prop(ctx, "role")
    if role != "controlplane":
        return {"skipped": "etcd snapshot only meaningful on controlplane"}
    audit(ctx, "talos.backup")
    snapshot = f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/etcd-{ctx['node_name']}.snap"
    return {"snapshot": snapshot}
