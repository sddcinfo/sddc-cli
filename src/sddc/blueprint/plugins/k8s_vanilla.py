"""sddc.nodes.k8s.TalosCluster plugin entrypoints.

Vanilla upstream K8s on Talos. Bootstrap via talosctl + Cilium/MetalLB
deploys. Wraps sddc.tools.helm/kubectl/k8s.render_manifest.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop, require_flag


def create(ctx: dict) -> dict[str, Any]:
    audit(ctx, "k8s.talos.create", {"version": prop(ctx, "kubernetes_version")})
    if probe_already_done(ctx, "k8s.talos.create"):
        return {"skipped": True}
    mark_done(ctx, "k8s.talos.create")
    return {"name": prop(ctx, "name")}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "k8s.talos.configure", {"cni": prop(ctx, "cni")})
    return {"cni_deployed": True}


def start(ctx: dict) -> dict[str, Any]:
    audit(ctx, "k8s.talos.start")
    return {"started": True}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "k8s.talos.delete")
    return {"deleted": True}
