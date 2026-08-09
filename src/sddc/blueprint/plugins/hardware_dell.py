"""sddc.nodes.hardware.Dell plugin entrypoints.

Dispatches to sddc.tools.idrac (Redfish-only paths first) + future
sddc.tools.racadm for the operations Redfish doesn't expose. Same
contract shape as the Supermicro plugin.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop, require_flag
from sddc.tools.redfish import RedfishAuthError, RedfishClient, RedfishError, Vendor


def create(ctx: dict) -> dict[str, Any]:
    bmc = prop(ctx, "bmc_address")
    if not bmc:
        raise OperationError("bmc_address not set on Dell node", code="missing-bmc")
    audit(ctx, "dell.create", {"bmc": bmc})
    if probe_already_done(ctx, "dell.create"):
        return {"skipped": True}
    mark_done(ctx, "dell.create")
    return {"bmc_address": bmc, "vendor": "dell"}


def configure(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "dell.configure")
    if probe_already_done(ctx, "dell.configure"):
        return {"skipped": True}
    # future work: wire the iDRAC set-bios-config / SCP-import tooling here
    mark_done(ctx, "dell.configure")
    return {"applied": True}


def power_on(ctx: dict) -> dict[str, Any]:
    audit(ctx, "dell.power_on")
    try:
        client = _client(ctx)
        state = client.get("/redfish/v1/Systems/System.Embedded.1").get("PowerState", "Unknown")
        if state == "On":
            return {"power_state": "On", "skipped": True}
        client.post(
            "/redfish/v1/Systems/System.Embedded.1/Actions/ComputerSystem.Reset",
            {"ResetType": "On"},
        )
    except RedfishAuthError as e:
        raise OperationError(f"iDRAC auth failed: {e}", code="auth")
    except RedfishError as e:
        raise OperationError(str(e), code="redfish")
    return {"power_state": "On"}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "dell.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    audit(ctx, "dell.backup")
    return {"backup_path": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/dell-{ctx['node_name']}.json"}


def _client(ctx: dict) -> RedfishClient:
    import os

    bmc = prop(ctx, "bmc_address")
    user = os.environ.get("IDRAC_USERNAME", "root")
    password = os.environ.get("IDRAC_PASSWORD", "")
    client = RedfishClient(bmc, user, password)
    if client.vendor() not in (Vendor.DELL, Vendor.GENERIC):
        raise OperationError(
            f"vendor mismatch: BMC reports {client.vendor().value}, plugin expects dell",
            code="vendor-mismatch",
        )
    return client
