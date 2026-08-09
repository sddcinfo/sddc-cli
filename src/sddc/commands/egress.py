"""The Japanese egress node: plan, bring up, check.

`plan` is the one to run first and changes nothing. It names the WARP device
profile it would create and the excludes it would add, because that is the step
that can lock the box out of itself if it is wrong, and reading it beforehand is
cheaper than recovering from it.
"""

from __future__ import annotations

import json
from pathlib import Path

import click
import yaml

from sddc.creds import get_credential, set_credentials, state_root
from sddc.egress import update as egress_update
from sddc.egress import zerotrust
from sddc.egress.lifecycle import Node
from sddc.egress.lifecycle import plan as plan_node
from sddc.egress.lifecycle import up as bring_up
from sddc.output import SddcError, get_json_mode

NODES = "provisioning/vultr/nodes.yaml"

# Where a rotated token is stored, per role. There are two because the
# applications are gated separately: the relay pair is what the calling Worker
# holds, the monitor pair is what an operator uses to ask the box how it is.
# Sending one at the other's application is a 403, which reads exactly like a
# box that is down.
CRED_KEYS = {
    "relay": ("EGRESS_PROXY_ACCESS_ID", "EGRESS_PROXY_ACCESS_SECRET"),
    "monitor": ("EGRESS_MONITOR_ACCESS_ID", "EGRESS_MONITOR_ACCESS_SECRET"),
}


def _node(name: str) -> Node:
    path = state_root() / NODES
    if not path.exists():
        raise SddcError(f"no node descriptors at {path}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    held = (data.get("nodes") or {}).get(name)
    if not held:
        known = ", ".join(sorted(data.get("nodes") or {})) or "none"
        raise SddcError(f"unknown node {name!r} (known: {known})")
    return Node(
        name=name,
        label=held["label"],
        account=held["account"],
        region=held["region"],
        plan=held["plan"],
        os_name=held.get("os_name", "Debian 13"),
        lifecycle=held.get("lifecycle", "permanent"),
        # Defaults to true, so a node that says nothing is treated as holding
        # something. Being wrong that way costs a snapshot; being wrong the
        # other way costs whatever was on the disk.
        stateful=bool(held.get("stateful", True)),
        egress_bypass_v4=list(held.get("egress_bypass_v4") or []),
    )


def _state_sha() -> str:
    """The state repo's HEAD, reported by the box's /health.

    So a box can be asked which version of this configuration it is running,
    which is the difference between diagnosing drift and guessing at it.
    """
    import subprocess

    try:
        found = subprocess.run(
            ["git", "-C", str(state_root()), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return found.stdout.strip() or "unknown"
    except OSError, subprocess.SubprocessError:
        return "unknown"


def _management_ip(given: str | None) -> str:
    held = given or get_credential("SDDC_MANAGEMENT_IP")
    if not held:
        raise SddcError(
            "the operator's management address is required: it is the break-glass "
            "SSH allow and a WARP split-tunnel exclude, and getting it wrong is "
            "how a box locks itself out. Pass --management-ip or set "
            "SDDC_MANAGEMENT_IP with `sddc creds set`."
        )
    return held


@click.group()
def egress():
    """The Japanese egress node."""


@egress.command("plan")
@click.argument("node", default="node-jp-1")
@click.option("--management-ip", default=None)
@click.pass_context
def plan_cmd(ctx, node, management_ip):
    """What `up` would change, without changing any of it."""
    held = plan_node(_node(node), _management_ip(management_ip))
    payload = {
        "node": held.node.label,
        "steps": held.steps,
        "hostnames": held.hostnames,
        "split_tunnel": held.split_tunnel,
    }
    if get_json_mode(ctx):
        click.echo(json.dumps(payload, indent=2, default=str))
        return
    click.echo(f"{held.node.label} ({held.node.region}, {held.node.plan})")
    for step in held.steps:
        click.echo(f"  {step}")
    click.echo("\nhostnames:")
    for role, host in held.hostnames.items():
        click.echo(f"  {role:<7} {host}")
    click.echo("\nWARP device profile:")
    for key, value in held.split_tunnel.items():
        click.echo(f"  {key}: {value}")


@egress.command("up")
@click.argument("node", default="node-jp-1")
@click.option("--management-ip", default=None)
@click.option("--ssh-public-key", type=click.Path(exists=True), default=None)
@click.option("--snapshot", "snapshot_id", default=None, help="Completed snapshot to fall back to.")
@click.option(
    "--discard-disk",
    is_flag=True,
    help="The owner has stated there is nothing on this disk worth keeping.",
)
@click.option("--yes", is_flag=True, help="Required: step 4 rebuilds the box.")
@click.pass_context
def up_cmd(ctx, node, management_ip, ssh_public_key, snapshot_id, discard_disk, yes):
    """Bring the node up, rebuilding it in place."""
    descriptor = _node(node)
    address = _management_ip(management_ip)
    if not yes:
        raise SddcError(
            f"would rebuild {descriptor.label}, which erases its disk and keeps its "
            f"address; run `sddc egress plan {node}` first, then pass --yes"
        )

    key_path = Path(ssh_public_key) if ssh_public_key else Path.home() / ".ssh" / "id_ed25519.pub"
    if not key_path.exists():
        raise SddcError(f"no SSH public key at {key_path}; pass --ssh-public-key")

    report = bring_up(
        descriptor,
        address,
        key_path.read_text(encoding="utf-8").strip(),
        _state_sha(),
        discard_disk=discard_disk,
        snapshot_id=snapshot_id,
    )
    click.echo(json.dumps(report, indent=2, default=str))


@egress.command("update")
@click.argument("node", default="node-jp-1")
@click.option("--management-ip", default=None)
@click.option("--ssh-public-key", type=click.Path(exists=True), default=None)
@click.option(
    "--ssh-key",
    type=click.Path(exists=True),
    default=None,
    help="Private key to reach the box with. Defaults to the public key's pair.",
)
@click.option("--apply", "do_apply", is_flag=True, help="Write the changes, rather than listing them.")
@click.pass_context
def update_cmd(ctx, node, management_ip, ssh_public_key, ssh_key, do_apply):
    """Ship changed relay code and units to the running node.

    The same cloud-init `up` would render, minus a reinstall: the files come
    out of that render, so the two paths cannot drift. Anything only a boot can
    do is refused rather than half-done.
    """
    descriptor = _node(node)
    public_key = Path(ssh_public_key) if ssh_public_key else Path.home() / ".ssh" / "id_ed25519.pub"
    if not public_key.exists():
        raise SddcError(f"no SSH public key at {public_key}; pass --ssh-public-key")
    private_key = Path(ssh_key) if ssh_key else public_key.with_suffix("")
    if not private_key.exists():
        raise SddcError(f"no private key at {private_key}; pass --ssh-key")

    rendered = egress_update.render_for(
        descriptor,
        management_ip=_management_ip(management_ip),
        ssh_public_key=public_key.read_text(encoding="utf-8").strip(),
        git_commit_sha=_state_sha(),
    )

    if not do_apply:
        intended = egress_update.plan(descriptor, rendered, key=str(private_key))
        payload = {
            "changed": intended.changed,
            "units": intended.units,
            "firewall": intended.reload_firewall,
            "blocked": intended.blocked,
        }
        if get_json_mode(ctx):
            click.echo(json.dumps(payload, indent=2))
            return
        for reason in intended.blocked:
            click.echo(f"blocked: {reason}")
        if not intended.changed:
            click.echo(f"{descriptor.label} already matches its cloud-init")
            return
        for path in intended.changed:
            click.echo(f"  would write {path}")
        for unit in intended.units:
            click.echo(f"  would restart {unit}")
        click.echo("pass --apply to do it")
        return

    report = egress_update.apply(descriptor, rendered, key=str(private_key))
    click.echo(json.dumps(report, indent=2, default=str))
    if report.get("health") is None:
        raise SddcError(
            f"{descriptor.label} took the update but never answered /health afterwards; "
            f"check `sddc egress status {node}` and the units that were restarted"
        )


@egress.command("rotate-token")
@click.argument("node", default="node-jp-1")
@click.option(
    "--role",
    type=click.Choice(sorted(CRED_KEYS)),
    default="relay",
    help="Which application's token to rotate.",
)
@click.pass_context
def rotate_token_cmd(ctx, node, role):
    """Rotate an Access service token and store the new secret.

    This exists because Cloudflare returns a service-token secret only when the
    token is created or rotated. `up` on an estate that already has the token
    therefore comes back with a client id and no usable secret, and there is no
    read path that would recover it: rotating is the only way.

    The token id does not change, so the Access policies that reference it stay
    valid and nothing needs reconciling afterwards.
    """
    from sddc.cloudflare.access import AccessManager
    from sddc.cloudflare.client import get_client

    descriptor = _node(node)
    key_id, key_secret = CRED_KEYS[role]
    access = AccessManager(get_client())
    existing, action = access.ensure_service_token(f"{descriptor.name}-{role}")
    rotated = access.rotate_service_token(existing.id)
    if not rotated.client_secret:
        raise SddcError(f"rotating {existing.name} returned no secret, which should not happen; check the account")

    set_credentials({key_id: rotated.client_id, key_secret: rotated.client_secret})
    payload = {
        "token": existing.name,
        "token_id": rotated.id,
        "found": action,
        # The client id is not a secret and identifies which pair is in use.
        # The secret is written to the age store and is never printed.
        "client_id": rotated.client_id,
        "stored": [key_id, key_secret],
    }
    if get_json_mode(ctx):
        click.echo(json.dumps(payload, indent=2))
        return
    click.echo(f"rotated {existing.name} ({action})")
    click.echo(f"  client id: {rotated.client_id}")
    click.echo(f"  secret written to the age store as {key_secret}, not printed")


@egress.command("status")
@click.argument("node", default="node-jp-1")
@click.pass_context
def status_cmd(ctx, node):
    """What the box says about itself, through the tunnel."""
    import httpx

    descriptor = _node(node)
    names = zerotrust.hostnames(descriptor.name)
    # The monitor token, not the relay one. Each application is gated by its
    # own token, and presenting the wrong one gets a 403 that reads exactly
    # like a box that is down.
    key_id, key_secret = CRED_KEYS["monitor"]
    client_id = get_credential(key_id)
    client_secret = get_credential(key_secret)
    if not client_id or not client_secret:
        raise SddcError(
            f"{key_id} and {key_secret} are needed to reach the health endpoint. "
            f"They are the monitor Access service token: mint them with "
            f"`sddc egress rotate-token {node} --role monitor`."
        )

    try:
        response = httpx.get(
            f"https://{names['health']}/health",
            headers=zerotrust.access_headers(client_id, client_secret),
            timeout=15,
        )
    except httpx.HTTPError as exc:
        raise SddcError(f"{names['health']} did not answer: {exc}") from exc

    # A 503 is the box saying it is degraded, which is an answer worth printing
    # rather than an error to raise. Anything without a JSON body is not.
    try:
        body = response.json()
    except ValueError:
        raise SddcError(f"{names['health']} answered {response.status_code} with no JSON") from None
    click.echo(json.dumps(body, indent=2))
    if response.status_code != 200:
        ctx.exit(1)
