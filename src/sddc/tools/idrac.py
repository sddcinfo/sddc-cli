"""Dell iDRAC9 Redfish toolset - parity to sddc.tools.sum (Supermicro).

Redfish-only paths first. The handful of operations Redfish does NOT
expose (PERC RAID lifecycle on some firmware, license import) belong
in a future sddc.tools.racadm SSH companion - they're capability-gated
in the hardware_dell plugin so blueprints can constrain by capability
without naming the vendor.

Reference docs (read-only - never imported as a runtime dep):
  - https://developer.dell.com/apis/2978/versions/5.xx/openapi.yaml
  - https://github.com/dell/iDRAC-Redfish-Scripting (Python sample sequences)
"""

from __future__ import annotations

import time
from typing import Any

from sddc.tools.redfish import RedfishClient, RedfishError, Vendor

# iDRAC-specific Redfish resource paths.
SYSTEM_PATH = "/redfish/v1/Systems/System.Embedded.1"
MANAGER_PATH = "/redfish/v1/Managers/iDRAC.Embedded.1"
BIOS_PATH = f"{SYSTEM_PATH}/Bios"
BIOS_SETTINGS_PATH = f"{BIOS_PATH}/Settings"
RESET_ACTION = f"{SYSTEM_PATH}/Actions/ComputerSystem.Reset"
VIRTUAL_MEDIA_PATH = f"{MANAGER_PATH}/VirtualMedia"
SIMPLE_UPDATE_ACTION = "/redfish/v1/UpdateService/Actions/UpdateService.SimpleUpdate"


class IDRACError(RedfishError):
    """iDRAC-specific failure (subclass of RedfishError for shared handling)."""


def _ensure_dell(client: RedfishClient) -> None:
    if client.vendor() not in (Vendor.DELL, Vendor.GENERIC):
        raise IDRACError(f"vendor mismatch: BMC reports {client.vendor().value}, expected dell")


def get_bios_config(client: RedfishClient) -> dict[str, Any]:
    """Return the live BIOS attribute set."""
    _ensure_dell(client)
    data = client.get(BIOS_PATH)
    return data.get("Attributes", {}) or {}


def set_bios_config(client: RedfishClient, attributes: dict[str, Any]) -> dict[str, Any]:
    """Stage BIOS attribute changes via Settings; reboot to apply.

    Returns the response from PATCH (carries the JobId on iDRAC).
    """
    _ensure_dell(client)
    payload = {"Attributes": dict(attributes)}
    return client.patch(BIOS_SETTINGS_PATH, payload)


def import_system_configuration(client: RedfishClient, scp_xml: str) -> dict[str, Any]:
    """Apply a Server Configuration Profile (SCP) XML - Dell's BIOS-as-XML.

    SCP is the comprehensive BIOS+iDRAC config bundle; the XML is what
    `racadm get -t xml` produces. Useful for cloning a known-good
    BIOS state across the fleet.
    """
    _ensure_dell(client)
    payload = {
        "ImportBuffer": scp_xml,
        "ShareParameters": {"Target": "ALL"},
    }
    return client.post(
        "/redfish/v1/Managers/iDRAC.Embedded.1/Actions/Oem/EID_674_Manager.ImportSystemConfiguration",
        payload,
    )


def update_firmware_via_simple_update(
    client: RedfishClient,
    image_uri: str,
    *,
    apply_now: bool = True,
) -> dict[str, Any]:
    """Stage a firmware update via Redfish SimpleUpdate action.

    `image_uri` is an HTTP/HTTPS URL the iDRAC pulls from. iDRAC supports
    .exe (BIOS), .d7 (iDRAC), .pkg (LCC) etc.
    """
    _ensure_dell(client)
    payload = {"ImageURI": image_uri}
    if apply_now:
        payload["@Redfish.OperationApplyTime"] = "Immediate"
    return client.post(SIMPLE_UPDATE_ACTION, payload)


def set_one_time_boot(client: RedfishClient, target: str) -> dict[str, Any]:
    """Set BootSourceOverride for the next boot only. target ∈
    {Pxe, Hdd, Cd, BiosSetup, UefiTarget, ...}."""
    _ensure_dell(client)
    return client.patch(
        SYSTEM_PATH,
        {
            "Boot": {
                "BootSourceOverrideEnabled": "Once",
                "BootSourceOverrideTarget": target,
            }
        },
    )


def attach_virtual_media(
    client: RedfishClient,
    *,
    image_url: str,
    media_id: str = "RemovableDisk",
) -> dict[str, Any]:
    """Insert an HTTP-served ISO / image as virtual media."""
    _ensure_dell(client)
    return client.post(
        f"{VIRTUAL_MEDIA_PATH}/{media_id}/Actions/VirtualMedia.InsertMedia",
        {"Image": image_url, "Inserted": True, "WriteProtected": True},
    )


def eject_virtual_media(client: RedfishClient, media_id: str = "RemovableDisk") -> dict[str, Any]:
    _ensure_dell(client)
    return client.post(
        f"{VIRTUAL_MEDIA_PATH}/{media_id}/Actions/VirtualMedia.EjectMedia",
        {},
    )


def power_cycle(client: RedfishClient, *, force: bool = False) -> dict[str, Any]:
    _ensure_dell(client)
    reset_type = "ForceRestart" if force else "GracefulRestart"
    return client.post(RESET_ACTION, {"ResetType": reset_type})


def wait_for_reachable(client: RedfishClient, *, timeout_s: int = 600, poll_s: int = 15) -> None:
    """Poll the system endpoint until it answers. Used after a reboot."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            client.get(SYSTEM_PATH)
            return
        except RedfishError:
            time.sleep(poll_s)
    raise IDRACError(f"iDRAC did not become reachable within {timeout_s}s")
