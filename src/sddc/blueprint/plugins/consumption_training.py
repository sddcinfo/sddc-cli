"""sddc.nodes.consumption.TrainingStack plugin entrypoints.

ClearML server + agents + Kubeflow Training Operator. Enterprise
features explicitly disabled (CI-checked elsewhere).
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop


def create(ctx: dict) -> dict[str, Any]:
    if prop(ctx, "enterprise"):
        raise OperationError(
            "TrainingStack.enterprise must be false (we ship the OSS edition only).",
            code="bad-property",
        )
    audit(ctx, "training.create")
    if probe_already_done(ctx, "training.create"):
        return {"skipped": True}
    mark_done(ctx, "training.create")
    domain = prop(ctx, "domain", "sddc.local")
    return {
        "namespace": prop(ctx, "tenant_namespace"),
        "clearml_url": f"https://clearml.{domain}",
    }


def configure(ctx: dict) -> dict[str, Any]:
    audit(
        ctx,
        "training.configure",
        {
            "kubeflow": prop(ctx, "enable_kubeflow"),
            "agents_per_queue": prop(ctx, "agents_per_queue"),
        },
    )
    return {"applied": True}


def delete(ctx: dict) -> dict[str, Any]:
    audit(ctx, "training.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    """ClearML mongo + elastic snapshot via Helm post-install hook."""
    audit(ctx, "training.backup")
    return {
        "mongo_snapshot": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/clearml-mongo.snap",
        "elastic_snapshot": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/clearml-elastic.snap",
    }
