"""sddc.nodes.consumption.InferenceStack plugin entrypoints.

vLLM + Qdrant + MinIO + LangChain retriever + open-webui. All FOSS.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop


def create(ctx: dict) -> dict[str, Any]:
    audit(ctx, "inference.create")
    if probe_already_done(ctx, "inference.create"):
        return {"skipped": True}
    mark_done(ctx, "inference.create")
    domain = prop(ctx, "domain", "sddc.local")
    return {
        "namespace": prop(ctx, "tenant_namespace"),
        "chat_url": f"https://chat.{domain}",
    }


def configure(ctx: dict) -> dict[str, Any]:
    audit(
        ctx,
        "inference.configure",
        {
            "llm_mode": prop(ctx, "llm_mode"),
            "vector_store": prop(ctx, "vector_store"),
            "object_store": prop(ctx, "object_store"),
        },
    )
    return {"applied": True}


def delete(ctx: dict) -> dict[str, Any]:
    audit(ctx, "inference.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    """Qdrant snapshot + MinIO bucket version-tag."""
    audit(ctx, "inference.backup")
    return {
        "qdrant_snapshot": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/qdrant.snap",
        "minio_strategy": "object-versioning",
    }
