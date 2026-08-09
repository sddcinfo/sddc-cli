"""sddc.nodes.consumption.GPUScheduler plugin entrypoints.

Installs NVIDIA GPU Operator + KAI Scheduler via Helm/ArgoCD.
Per the plan, xOpera owns creation but ArgoCD owns ongoing
reconciliation (matches existing kube-prometheus-stack pattern).
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done, prop


def create(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gpu_scheduler.create", {"gpu_arch": prop(ctx, "gpu_arch")})
    if probe_already_done(ctx, "gpu_scheduler.create"):
        return {"skipped": True}
    mark_done(ctx, "gpu_scheduler.create")
    return {
        "scheduler_name": "kai-scheduler",
        "default_queue": _first_queue_name(ctx) or "research",
        "priority_classes": ["kai-low", "kai-medium", "kai-high", "kai-critical"],
    }


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gpu_scheduler.configure")
    return {
        "queues_applied": [q.get("name") for q in (prop(ctx, "queues") or [])],
        "mig": prop(ctx, "enable_mig"),
        "time_slicing": prop(ctx, "enable_time_slicing"),
        "fractional": prop(ctx, "enable_fractional"),
        "dra": prop(ctx, "enable_dra"),
    }


def delete(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gpu_scheduler.delete")
    return {"deleted": True}


def _first_queue_name(ctx: dict) -> str | None:
    queues = prop(ctx, "queues") or []
    return queues[0].get("name") if queues else None
