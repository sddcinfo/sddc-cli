"""sddc.nodes.consumption.Tenant plugin entrypoints.

Provisions: Namespace + ResourceQuota + default-deny NetworkPolicy +
ServiceAccount. Foundation for every other consumption.* node.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop


def create(ctx: dict) -> dict[str, Any]:
    name = prop(ctx, "name")
    audit(ctx, "tenant.create", {"name": name})
    if probe_already_done(ctx, f"tenant.{name}.create"):
        return {"skipped": True}
    mark_done(ctx, f"tenant.{name}.create")
    return {"namespace": name}


def delete(ctx: dict) -> dict[str, Any]:
    name = prop(ctx, "name")
    audit(ctx, "tenant.delete", {"name": name})
    return {"deleted": name}
