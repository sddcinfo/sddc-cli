"""sddc.nodes.storage.MinIOTenant plugin entrypoints.

MinIO Operator-managed tenant. AGPL-3.0 component - internal use OK;
swap to SeaweedFS at the consumption blueprint level if redistribution.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop


def create(ctx: dict) -> dict[str, Any]:
    audit(ctx, "minio.create", {"buckets": prop(ctx, "buckets")})
    if probe_already_done(ctx, "minio.create"):
        return {"skipped": True}
    mark_done(ctx, "minio.create")
    return {"created": True, "buckets": prop(ctx, "buckets") or []}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "minio.configure")
    return {"applied": True}


def delete(ctx: dict) -> dict[str, Any]:
    audit(ctx, "minio.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    audit(ctx, "minio.backup")
    return {"strategy": "object-versioning + mc mirror to peer if present"}
