"""Vultr instance operations: list, snapshot, restore, rebuild.

`rebuild` is the interesting one, and most of what it does is refuse. It
reinstalls a machine in place so its address survives, which also means the disk
does not, and the Japanese egress node is a machine nobody here holds a key
for. So it will not run without a snapshot that has actually finished, is of
that exact instance, and has been recorded.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import click

from sddc.output import SddcError, get_json_mode
from sddc.vultr import (
    SnapshotNotRestorable,
    VultrAccountError,
    VultrError,
    get_client,
)


def _client(account: str | None):
    try:
        return get_client(account)
    except (VultrAccountError, VultrError) as exc:
        raise SddcError(str(exc)) from exc


def _emit(ctx, payload: object, human: str) -> None:
    if get_json_mode(ctx):
        click.echo(json.dumps(payload, indent=2, default=str))
    else:
        click.echo(human)


@click.group()
@click.option("--account", "-A", default=None, help="Vultr account name.")
@click.pass_context
def vultr(ctx, account):
    """Vultr instances for the sddcinfo estate."""
    ctx.ensure_object(dict)
    ctx.obj["account"] = account


@vultr.command("list-instances")
@click.pass_context
def list_instances(ctx):
    """Every instance in the account."""
    client = _client(ctx.obj["account"])
    instances = client.list_instances()
    rows = [
        {
            "id": held.get("id"),
            "label": held.get("label"),
            "ip": held.get("main_ip"),
            "region": held.get("region"),
            "plan": held.get("plan"),
            "status": held.get("status"),
            "power": held.get("power_status"),
            "os": held.get("os"),
        }
        for held in instances
    ]
    _emit(
        ctx,
        rows,
        "\n".join(
            f"{row['label']:<20} {row['ip']:<16} {row['region']:<6} {row['plan']:<12} {row['status']}" for row in rows
        )
        or "no instances",
    )


def _resolve_instance(client, label_or_id: str) -> dict:
    instance = client.get_instance_by_label(label_or_id) or client.get_instance(label_or_id)
    if not instance:
        raise SddcError(f"no instance matching {label_or_id!r}")
    return instance


@vultr.command("user-data")
@click.argument("instance")
@click.pass_context
def user_data(ctx, instance):
    """What cloud-init will be served at this instance's next boot.

    Reports the shape of it rather than the content, because a real one carries
    an enrolment token. That is enough to answer the question this exists for:
    whether a box that reinstalled came up with the configuration we rendered,
    or with the scrub stub that replaces it afterwards.
    """
    client = _client(ctx.obj["account"])
    held = _resolve_instance(client, instance)
    body = client.get_user_data(held["id"])
    lines = body.splitlines()
    scrubbed = "Scrubbed after enrolment" in body
    payload = {
        "instance": held.get("label"),
        "bytes": len(body),
        "lines": len(lines),
        "scrubbed": scrubbed,
        "first_line": lines[0] if lines else "",
    }
    _emit(
        ctx,
        payload,
        f"{payload['instance']}: {payload['bytes']} bytes, {payload['lines']} lines, "
        f"{'the scrub stub' if scrubbed else 'a rendered config'}",
    )


@vultr.command("snapshot")
@click.argument("instance")
@click.option("--wait/--no-wait", default=True, help="Wait for a terminal state.")
@click.pass_context
def snapshot(ctx, instance, wait):
    """Snapshot an instance, and by default wait for it to actually finish."""
    client = _client(ctx.obj["account"])
    target = _resolve_instance(client, instance)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    description = f"sddc pre-rebuild {target.get('label')} {stamp}"

    created = client.create_snapshot(target["id"], description)
    snapshot_id = created.get("id")
    click.echo(f"snapshot {snapshot_id} requested for {target.get('label')}")

    if not wait:
        _emit(ctx, created, "not waiting; check with `sddc vultr snapshots`")
        return

    # Vultr documents this taking up to half an hour, so waiting is the default
    # and the alternative is explicit.
    click.echo("waiting for it to complete (this can take up to 30 minutes)")
    settled = client.wait_for_snapshot(snapshot_id)
    if not settled:
        raise SddcError(f"snapshot {snapshot_id} did not reach a terminal state")
    try:
        client.snapshot_is_restorable(settled, target)
    except SnapshotNotRestorable as exc:
        raise SddcError(str(exc)) from exc
    _emit(ctx, settled, f"snapshot {snapshot_id} complete, {settled.get('size')} bytes")


@vultr.command("snapshots")
@click.pass_context
def snapshots(ctx):
    """Every snapshot in the account, with the state that decides if it is usable."""
    client = _client(ctx.obj["account"])
    rows = [
        {
            "id": held.get("id"),
            "instance_id": held.get("instance_id"),
            "status": held.get("status"),
            "size": held.get("size"),
            "created": held.get("date_created"),
            "description": held.get("description"),
        }
        for held in client.list_snapshots()
    ]
    _emit(
        ctx,
        rows,
        "\n".join(f"{row['id']:<38} {str(row['status']):<10} {row['description']}" for row in rows) or "no snapshots",
    )


@vultr.command("restore")
@click.argument("instance")
@click.argument("snapshot_id")
@click.option("--yes", is_flag=True, help="Required: this replaces the instance's disk.")
@click.pass_context
def restore(ctx, instance, snapshot_id, yes):
    """Restore a snapshot onto an existing instance, keeping its address."""
    client = _client(ctx.obj["account"])
    target = _resolve_instance(client, instance)
    held = client.get_snapshot(snapshot_id)
    try:
        client.snapshot_is_restorable(held, target)
    except SnapshotNotRestorable as exc:
        raise SddcError(str(exc)) from exc
    if not yes:
        raise SddcError(
            f"would restore {snapshot_id} onto {target.get('label')} "
            f"({target.get('main_ip')}), replacing its disk; pass --yes"
        )
    client.restore_snapshot(target["id"], snapshot_id)
    _emit(ctx, {"instance": target["id"], "snapshot": snapshot_id}, "restore started")


@vultr.command("verify-snapshot")
@click.argument("snapshot_id")
@click.option("--region", default=None, help="Region for the throwaway instance.")
@click.option("--plan", default=None, help="Plan for the throwaway instance.")
@click.pass_context
def verify_snapshot(ctx, snapshot_id, region, plan):
    """Boot a throwaway instance from a snapshot, to prove it restores.

    A snapshot that has never been restored is a belief, not a backup. This is
    the step that turns it into one, and it is the precondition for reinstalling
    a machine whose contents nobody can see.
    """
    client = _client(ctx.obj["account"])
    held = client.get_snapshot(snapshot_id)
    if not held:
        raise SddcError(f"no snapshot {snapshot_id}")
    if held.get("status") != "complete":
        raise SddcError(f"snapshot {snapshot_id} is {held.get('status')!r}, not complete")

    origin = client.get_instance(str(held.get("instance_id") or "")) or {}
    created = client.create_instance(
        region=region or origin.get("region") or "itm",
        plan=plan or origin.get("plan") or "vhf-1c-1gb",
        label=f"snapshot-verify-{snapshot_id[:8]}",
        snapshot_id=snapshot_id,
    )
    click.echo(f"booting {created.get('id')} from {snapshot_id}")
    settled = client.wait_for_instance(created["id"])
    if not settled:
        raise SddcError(
            f"instance {created.get('id')} never came up; the snapshot did not restore. "
            f"It is still there for inspection, and must be deleted by hand."
        )
    _emit(
        ctx,
        settled,
        f"restored to {settled.get('main_ip')} as {settled.get('label')}; "
        f"inspect it, then delete it with `sddc vultr delete {settled.get('id')} --yes`",
    )


@vultr.command("delete")
@click.argument("instance")
@click.option("--yes", is_flag=True, help="Required.")
@click.pass_context
def delete(ctx, instance, yes):
    """Delete an instance. Intended for the throwaway verification machine."""
    client = _client(ctx.obj["account"])
    target = _resolve_instance(client, instance)
    if target.get("lifecycle") == "permanent":
        raise SddcError(f"{target.get('label')} is permanent infrastructure")
    if not yes:
        raise SddcError(f"would delete {target.get('label')} ({target.get('main_ip')}); pass --yes")
    if not client.delete_instance(target["id"]):
        raise SddcError(f"could not delete {target['id']}")
    _emit(ctx, {"deleted": target["id"]}, f"deleted {target.get('label')}")


@vultr.command("rebuild")
@click.argument("instance")
@click.option("--os-name", default="Debian 13", help="OS to install, resolved by name.")
@click.option("--user-data", type=click.Path(exists=True), help="cloud-init file.")
@click.option("--snapshot", "snapshot_id", default=None, help="Proven snapshot to fall back to.")
@click.option(
    "--discard-disk",
    is_flag=True,
    help="The owner has stated there is nothing on this disk worth keeping.",
)
@click.option("--yes", is_flag=True, help="Required: this erases the disk.")
@click.pass_context
def rebuild(ctx, instance, os_name, user_data, snapshot_id, discard_disk, yes):
    """Reinstall an instance in place, keeping its address.

    Reinstalling keeps the address and destroys everything else, so by default
    the only thing standing between a mistake and a permanent loss is a snapshot
    that has genuinely completed and is genuinely of this machine. That is
    checked rather than trusted, because a pending Vultr snapshot lists exactly
    like a finished one.

    `--discard-disk` is the way past it, and it is deliberately a separate flag
    rather than the absence of one. Someone who knows the disk holds nothing has
    to say so, and the next person to run this without knowing that still meets
    the guard.
    """
    client = _client(ctx.obj["account"])
    target = _resolve_instance(client, instance)

    held = None
    if snapshot_id:
        held = client.get_snapshot(snapshot_id)
        try:
            client.snapshot_is_restorable(held, target)
        except SnapshotNotRestorable as exc:
            raise SddcError(f"refusing to rebuild: {exc}") from exc
    elif not discard_disk:
        raise SddcError(
            f"refusing to rebuild {target.get('label')}: pass --snapshot with a completed "
            f"snapshot, or --discard-disk if its contents are known to be worthless"
        )

    os_id = client.resolve_os_id(os_name)
    payload = None
    if user_data:
        with open(user_data, "rb") as handle:
            payload = base64.b64encode(handle.read()).decode("ascii")

    plan = {
        "instance": target["id"],
        "label": target.get("label"),
        "ip": target.get("main_ip"),
        "os_name": os_name,
        "os_id": os_id,
        "snapshot": snapshot_id or "none (--discard-disk)",
        "snapshot_status": (held or {}).get("status"),
        "user_data_bytes": len(payload or ""),
    }
    if not yes:
        _emit(ctx, plan, json.dumps(plan, indent=2) + "\n\nwould rebuild; pass --yes")
        return

    client.rebuild_instance(target["id"], os_id, payload)
    click.echo(f"rebuilding {target.get('label')} ({target.get('main_ip')})")
    settled = client.wait_for_instance(target["id"])
    if not settled:
        recovery = (
            f"restore with `sddc vultr restore {target['id']} {snapshot_id} --yes`"
            if snapshot_id
            else "there is no snapshot to restore, since --discard-disk was used"
        )
        raise SddcError(f"{target.get('label')} did not come back; {recovery}")
    _emit(ctx, settled, f"rebuilt {settled.get('label')} at {settled.get('main_ip')}")
