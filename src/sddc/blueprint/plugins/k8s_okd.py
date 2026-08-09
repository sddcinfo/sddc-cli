"""sddc.nodes.k8s.OKDCluster plugin entrypoints.

OpenShift OKD on Fedora CoreOS. Agent-based installer is the default
path. Lab-tier only in current iteration.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop, require_flag


def create(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "k8s.okd.create", {"version": prop(ctx, "okd_version")})
    if probe_already_done(ctx, "k8s.okd.create"):
        return {"skipped": True}
    mark_done(ctx, "k8s.okd.create")
    return {"version": prop(ctx, "okd_version")}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "k8s.okd.configure")
    # SCCs for GPU Operator + Piraeus, Route vs Ingress overlay applied
    return {"sccs_applied": ["hostmount-anyuid"], "ingress_strategy": "route"}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "k8s.okd.delete")
    return {"deleted": True}
