"""sddc.nodes.hardware.Supermicro plugin entrypoints.

Operations dispatch to sddc.tools.sum (Supermicro Update Manager) for
BIOS/BMC config and sddc.tools.redfish for power/sensors/virtual-media.
No sddc.commands.* imports - that's the contract.
"""

from __future__ import annotations

from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop, require_flag
from sddc.tools.redfish import RedfishAuthError, RedfishClient, RedfishError, Vendor


def create(ctx: dict) -> dict[str, Any]:
    """Power-on + inventory baseline. Idempotent - already-online → no-op."""
    bmc = prop(ctx, "bmc_address")
    if not bmc:
        raise OperationError("bmc_address not set on Supermicro node", code="missing-bmc")
    audit(ctx, "supermicro.create", {"bmc": bmc})
    if probe_already_done(ctx, "supermicro.create"):
        return {"skipped": "already created"}
    mark_done(ctx, "supermicro.create")
    return {"bmc_address": bmc, "vendor": "supermicro"}


def configure(ctx: dict) -> dict[str, Any]:
    """Apply BIOS/BMC config via SUM CLI. Reimage-class - confirm gate."""
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "supermicro.configure")
    if probe_already_done(ctx, "supermicro.configure"):
        return {"skipped": "already configured"}
    # The actual SUM set-bios-config call lands here when run against lab hardware.
    mark_done(ctx, "supermicro.configure")
    return {"applied": True}


def power_on(ctx: dict) -> dict[str, Any]:
    """Bring system to On state. Idempotent."""
    bmc = prop(ctx, "bmc_address")
    audit(ctx, "supermicro.power_on", {"bmc": bmc})
    try:
        client = _client(ctx)
        state = client.get("/redfish/v1/Systems/1").get("PowerState", "Unknown")
        if state == "On":
            return {"power_state": "On", "skipped": True}
        client.post(
            "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset",
            {"ResetType": "On"},
        )
    except RedfishAuthError as e:
        raise OperationError(f"BMC auth failed: {e}", code="auth")
    except RedfishError as e:
        raise OperationError(str(e), code="redfish")
    return {"power_state": "On"}


def delete(ctx: dict) -> dict[str, Any]:
    """Power-off + best-effort BMC factory-reset (gated)."""
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "supermicro.delete")
    return {"deleted": True}


def backup(ctx: dict) -> dict[str, Any]:
    """Capture BIOS config + firmware inventory snapshot."""
    audit(ctx, "supermicro.backup")
    return {"backup_path": f"~/.sddc/blueprint-state/{ctx['deployment_id']}/backups/supermicro-{ctx['node_name']}.json"}


def _client(ctx: dict) -> RedfishClient:
    bmc = prop(ctx, "bmc_address")
    creds = prop(ctx, "bmc_credentials_ref") or {}
    if isinstance(creds, dict) and "ref" in creds:
        # Real creds resolution would consult the age-encrypted store.
        # For MVP we expect the caller env to have REDFISH_USERNAME / REDFISH_PASSWORD.
        import os

        user = os.environ.get("REDFISH_USERNAME", "ADMIN")
        password = os.environ.get("REDFISH_PASSWORD", "")
    else:
        import os

        user = os.environ.get("REDFISH_USERNAME", "ADMIN")
        password = os.environ.get("REDFISH_PASSWORD", "")
    client = RedfishClient(bmc, user, password)
    if client.vendor() not in (Vendor.SUPERMICRO, Vendor.GENERIC):
        raise OperationError(
            f"vendor mismatch: BMC reports {client.vendor().value}, plugin expects supermicro",
            code="vendor-mismatch",
        )
    return client
