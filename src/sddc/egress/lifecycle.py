"""Bringing the Japanese egress node up, in the order that works.

Ported from the Mac fleet CLI's host lifecycle, minus the halves this estate has no use
for. The ordering is the whole value and is not negotiable, because it was
learned by locking a box out of itself:

  1. The enrolment token, because everything after it is scoped by its id. A
     device enrolled with a service token has no identity of its own, so the
     token is the only thing about it that is per node.
  2. Then the split tunnel, before the box can enrol. WARP captures the default
     route the moment it connects, so the excludes have to exist cloud-side and
     on a profile that actually matches this device. Get either wrong and the
     box comes up unreachable by both paths and stays that way through a reboot.
  3. Then the tunnel and its applications, so there is somewhere to connect to.
  4. Then mint the short-lived credentials, immediately before they are used.
  5. Then rebuild, which is the only destructive step.
  6. Then overwrite the stored user-data, once the box has proved it booted the
     configuration and survived its own firewall. Vultr retains what was
     submitted and cloud-init only shreds the on-disk copy.
"""

from __future__ import annotations

import secrets
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..creds import get_credential, set_credentials
from ..vultr import get_client as vultr_client
from . import zerotrust
from .provision import EgressCreds, as_user_data, render, scrub_user_data


def forget_host_key(host: str) -> None:
    """Drop a host key that a reinstall has just invalidated.

    Only ever called by the code that did the reinstalling. Strict checking
    stays on the rest of the time, which is the point: the alternative that
    people reach for is turning it off permanently, and then the warning never
    means anything again.
    """
    known = Path.home() / ".ssh" / "known_hosts"
    if not known.exists():
        return
    subprocess.run(
        ["ssh-keygen", "-f", str(known), "-R", host],
        capture_output=True,
        text=True,
        check=False,
    )


@dataclass
class Node:
    """The node descriptor, read from provisioning/vultr/nodes.yaml."""

    name: str
    label: str
    account: str
    region: str
    plan: str
    os_name: str = "Debian 13"
    lifecycle: str = "permanent"
    # Whether the disk holds anything worth getting back.
    #
    # Separate from `lifecycle`, which is about the instance: this node is
    # permanent because its address is the point, and stateless because every
    # byte on it comes from cloud-init or the age store. Nothing accumulates
    # there, so a snapshot of it would be a copy of something we can already
    # print, billed monthly per gigabyte.
    #
    # Declared on the node rather than passed per invocation, so the answer to
    # "is this disk worth keeping" is a property of the machine and not of
    # whoever happened to type the command.
    stateful: bool = True
    egress_bypass_v4: list[str] = field(default_factory=list)


@dataclass
class Plan:
    """What `up` would do, so it can be read before it is done."""

    steps: list[str]
    node: Node
    management_ip: str
    hostnames: dict[str, str]
    split_tunnel: dict[str, Any]


def plan(node: Node, management_ip: str) -> Plan:
    """Everything `up` would change, without changing any of it."""
    # Read rather than ensure: a plan that mints a token has changed something.
    # An absent token is reported as such and `up` will create it.
    access = zerotrust.AccessManager(zerotrust.get_client())
    held = access.get_service_token_by_name(f"{node.name}-warp-enroll")
    return Plan(
        steps=[
            f"ensure the {node.name}-warp-enroll token, which scopes the device profile",
            f"ensure WARP device profile sddc-{node.name}-egress, its match and its excludes",
            f"ensure tunnel sddc-{node.name}-mgmt, its routes and DNS",
            "reconcile the Access applications and their service tokens",
            "mint the tunnel, WARP enrolment and relay credentials",
            f"render cloud-init and rebuild {node.label} in place",
            "scrub the stored user-data once the box answers past its own firewall",
        ],
        node=node,
        management_ip=management_ip,
        hostnames=zerotrust.hostnames(node.name),
        split_tunnel=zerotrust.ensure_split_tunnel(
            node.name,
            management_ip,
            node.egress_bypass_v4,
            warp_token_id=held.id if held else None,
            dry_run=True,
        ),
    )


def up(
    node: Node,
    management_ip: str,
    ssh_public_key: str,
    git_commit_sha: str,
    *,
    discard_disk: bool = False,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    """Bring the node up. Destructive at step 4 and not before."""
    report: dict[str, Any] = {}

    access = zerotrust.AccessManager(zerotrust.get_client())

    # 1. The enrolment token first, because the split tunnel is scoped by it.
    # Its id is what the device profile matches on and is stable across
    # rotations, so it can be resolved here and the secret minted later.
    warp_token, _ = access.ensure_service_token(f"{node.name}-warp-enroll")

    # 2. The split tunnel, before the box can enrol. Full-tunnel WARP swallows
    # its own management plane without these, and the failure survives a reboot.
    report["split_tunnel"] = zerotrust.ensure_split_tunnel(
        node.name,
        management_ip,
        node.egress_bypass_v4,
        warp_token_id=warp_token.id,
    )

    # 3. Somewhere to connect to, and the applications in front of it.
    tunnel_id, tunnel_token = zerotrust.ensure_ingress(node.name)
    report["tunnel"] = tunnel_id

    ssh_token, _ = access.ensure_service_token(f"{node.name}-ssh")
    monitor_token, _ = access.ensure_service_token(f"{node.name}-monitor")
    relay_token, _ = access.ensure_service_token(f"{node.name}-relay")
    report["applications"] = zerotrust.ensure_applications(
        node.name,
        {
            "ssh": ssh_token.id,
            "monitor": monitor_token.id,
            "relay": relay_token.id,
        },
    )

    # 4. Short-lived credentials, minted immediately before they are used. The
    # WARP enrolment secret is the one that matters: Cloudflare only returns it
    # on create or rotate, and it must not outlive the boot that needs it.
    warp = access.rotate_service_token(warp_token.id)
    if not warp.client_secret:
        raise RuntimeError(f"WARP enrolment token for {node.name} returned no secret; rotate it by hand")
    # A token nothing authorises enrols nothing. Without this the box reads the
    # token from mdm.xml, is refused, falls back to the browser flow it has no
    # browser for, and comes up with no WARP registration and no error.
    report["enrolment_policy"] = zerotrust.ensure_enrolment_policy(node.name, warp.id)

    # Console and VNC only. SSH is key-only and reachable through the tunnel;
    # this exists so a bricked box is still recoverable. Which means it has to
    # be kept: generating it per rebuild and discarding it, as this did, is a
    # break-glass that breaks nothing open. A boot where the tunnel died and no
    # key was accepted left the console as the only way in and no password for
    # it, so the only remaining move was another rebuild.
    root_password = secrets.token_urlsafe(24)
    # The relay's own token, checked on every fetch behind Access. Kept for the
    # same reason as the password: generated and discarded, as both were, it is
    # a shared secret only one side knows, and the calling Worker cannot pass a
    # header it was never told. The relay answered 403 to everything.
    relay_secret = secrets.token_urlsafe(32)
    slug = node.name.replace("-", "_").upper()
    set_credentials(
        {
            f"EGRESS_ROOT_PASSWORD_{slug}": root_password,
            "EGRESS_PROXY_TOKEN": relay_secret,
        }
    )

    creds = EgressCreds(
        team_name=get_credential("CLOUDFLARE_TEAM_NAME") or "sddcinfo",
        warp_client_id=warp.client_id,
        warp_client_secret=warp.client_secret,
        mgmt_tunnel_token=tunnel_token,
        root_password=root_password,
        relay_token=relay_secret,
        searxng_secret=secrets.token_urlsafe(32),
    )

    rendered = render(
        node_name=node.label,
        creds=creds,
        management_ip=management_ip,
        ssh_public_key=ssh_public_key,
        git_commit_sha=git_commit_sha,
        egress_bypass_v4=node.egress_bypass_v4,
    )

    # 5. The destructive step, and the only one.
    client = vultr_client(node.account)
    instance = client.get_instance_by_label(node.label)
    if not instance:
        raise RuntimeError(f"no Vultr instance labelled {node.label}")
    if snapshot_id:
        client.snapshot_is_restorable(client.get_snapshot(snapshot_id), instance)
    elif not discard_disk and node.stateful:
        raise RuntimeError(
            f"refusing to rebuild {node.label}: pass a completed snapshot, or "
            f"discard_disk when its contents are known to be worthless"
        )

    os_id = client.resolve_os_id(node.os_name)
    client.rebuild_instance(instance["id"], os_id, as_user_data(rendered))
    settled, observed = client.wait_for_rebuild(instance["id"])
    if not settled:
        raise RuntimeError(f"{node.label} did not come back after the rebuild")
    # Checked rather than assumed. The reinstall endpoint accepts an os_id,
    # returns success, and reinstalls whatever was already there, so "the API
    # said yes" is not evidence that the box is running what was asked for.
    client.verify_os(instance["id"], os_id)
    # A reinstalled machine has a new host key, and the old one in known_hosts
    # turns the next SSH into a man-in-the-middle warning. That warning is
    # correct in general and wrong here, because the thing that replaced the
    # host is this function. Forgetting the key we just invalidated keeps the
    # check meaningful everywhere else instead of teaching an operator to
    # disable it.
    forget_host_key(node.label)
    report["instance"] = {
        "id": settled["id"],
        "ip": settled.get("main_ip"),
        "os": settled.get("os"),
        "rebuild_observed": observed,
    }

    # 6. The enrolment token has done its one job, but only once the box has
    # actually done it. Waiting for the tunnel to connect is what makes that
    # true rather than assumed: the token that connects it came from this
    # user-data, so a healthy tunnel is proof the machine booted and read it.
    #
    # Taking the token away any earlier is not a small ordering preference. It
    # is what happened here: the user-data was replaced with the stub while the
    # reinstall was still queued, and the box came up on the right OS with no
    # configuration on it at all.
    report["tunnel_connected"] = zerotrust.wait_for_tunnel(tunnel_id)
    if not report["tunnel_connected"]:
        raise RuntimeError(
            f"{node.label} reinstalled onto {settled.get('os')} but its tunnel never "
            f"connected, so the box is not running the configuration rendered for it. "
            f"The stored user-data has deliberately NOT been scrubbed, so the boot can "
            f"be diagnosed from the console; it still holds the enrolment token, so "
            f"revoke it by hand if this node is being abandoned rather than retried."
        )

    # And the boot is not over when the tunnel connects. cloudflared starts
    # before the firewall loads, so this waits for the box to speak from the
    # far side of its own lockdown. Skipped only when there is no monitor token
    # to ask with, in which case the weaker signal is all there is and the
    # report says which one was used.
    report["health"] = zerotrust.wait_for_health(node.name)
    if report["health"] is None:
        raise RuntimeError(
            f"{node.label} connected its tunnel but never answered /health with the "
            f"firewall applied, so it either did not finish booting or locked itself "
            f"out when the ruleset loaded. The stored user-data has deliberately NOT "
            f"been scrubbed. The console password is in the age store as "
            f"EGRESS_ROOT_PASSWORD_{node.name.replace('-', '_').upper()}. If the "
            f"monitor token is simply missing, mint it with "
            f"`sddc egress rotate-token {node.name} --role monitor` and re-run."
        )

    # Vultr keeps whatever user-data was submitted and cloud-init shreds only
    # the on-disk copy, so the API copy is overwritten now that it is spent.
    client.set_user_data(instance["id"], scrub_user_data())
    report["user_data"] = "scrubbed"
    report["relay_access"] = {
        "client_id": relay_token.client_id,
        # The secret is returned to the caller once, to be put into the Worker's
        # secrets. It is not stored here and is not printed.
        "has_secret": bool(relay_token.client_secret),
    }
    return report
