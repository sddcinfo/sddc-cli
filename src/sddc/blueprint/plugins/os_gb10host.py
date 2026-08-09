"""sddc.nodes.os.GB10HostOS plugin entrypoint.

GB10 host OS is already running - configure-only. No reimage path.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import audit, mark_done, probe_already_done


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "gb10host.configure")
    if probe_already_done(ctx, "gb10host.configure"):
        return {"skipped": True}
    mark_done(ctx, "gb10host.configure")
    return {"applied": True}
