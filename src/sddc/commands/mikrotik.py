"""MikroTik switch management commands: status, configure, verify, backup."""

import json

import click

from sddc.mikrotik import MikroTikError, get_mikrotik_client
from sddc.output import SddcError, get_json_mode, print_table, service_output


def _get_client():
    """Create MikroTikClient from environment variables."""
    return get_mikrotik_client()


@click.group()
def mikrotik():
    """MikroTik switch management commands."""
    pass


@mikrotik.command()
@click.pass_context
def status(ctx):
    """Show system info, interfaces, and bridge configuration."""
    jm = get_json_mode(ctx)
    try:
        client = _get_client()
        data = {}

        # System info
        sys_info = client.get_system_info()
        data.update(sys_info)

        # Interfaces
        data["interfaces"] = client.get_interfaces()

        # Bridge config
        bridges = client.get_bridge_config()
        if bridges:
            data["bridges"] = bridges

        service_output(data, jm)

    except MikroTikError as e:
        raise SddcError(str(e), json_mode=jm) from e


@mikrotik.command()
@click.option("--storage-mtu", default=None, type=int, help="MTU for SFP+ interfaces (default from config or 9000)")
@click.option("--mgmt-mtu", default=None, type=int, help="MTU for management interface (default from config or 1500)")
@click.pass_context
def configure(ctx, storage_mtu, mgmt_mtu):
    """Configure jumbo frames on SFP+ interfaces.

    Sets SFP+ ports to --storage-mtu and ether ports to --mgmt-mtu.
    Defaults come from cluster-config.json networks section.
    """
    jm = get_json_mode(ctx)
    try:
        # Resolve defaults from config when CLI flags not provided
        if storage_mtu is None or mgmt_mtu is None:
            try:
                from sddc.config import load_cluster_config

                config = load_cluster_config()
                networks = config.get("networks", {})
                if storage_mtu is None:
                    storage_mtu = networks.get("storage", {}).get("mtu", 9000)
                if mgmt_mtu is None:
                    mgmt_mtu = networks.get("management", {}).get("mtu", 1500)
            except Exception:
                storage_mtu = storage_mtu or 9000
                mgmt_mtu = mgmt_mtu or 1500

        client = _get_client()

        # L2MTU is typically MTU + 100 for storage, same for management
        storage_l2mtu = storage_mtu + 100
        mgmt_l2mtu = mgmt_mtu

        result = client.configure_jumbo_frames(
            storage_mtu=storage_mtu,
            storage_l2mtu=storage_l2mtu,
            mgmt_mtu=mgmt_mtu,
            mgmt_l2mtu=mgmt_l2mtu,
        )

        if jm:
            click.echo(json.dumps(result, indent=2))
        else:
            if result.get("sfp_configured"):
                click.echo(f"SFP+ interfaces configured (MTU {storage_mtu}):")
                for name in result["sfp_configured"]:
                    click.echo(f"  {name}")
            if result.get("ether_configured"):
                click.echo(f"Ether interfaces configured (MTU {mgmt_mtu}):")
                for name in result["ether_configured"]:
                    click.echo(f"  {name}")
            if result.get("errors"):
                click.echo("Errors:", err=True)
                for err in result["errors"]:
                    click.echo(f"  {err}", err=True)
                raise click.exceptions.Exit(1)

    except MikroTikError as e:
        raise SddcError(str(e), json_mode=jm) from e


@mikrotik.command()
@click.pass_context
def verify(ctx):
    """Verify MTU configuration on all interfaces.

    Checks that SFP+ interfaces have MTU 9000 and ether interfaces
    have MTU 1500.
    """
    jm = get_json_mode(ctx)
    try:
        client = _get_client()
        interfaces = client.verify_config()

        if jm:
            click.echo(json.dumps({"interfaces": interfaces}, indent=2))
        else:
            all_ok = all(iface["ok"] for iface in interfaces)

            click.echo("Interface MTU Verification:")
            print_table(
                [
                    {
                        "name": iface["name"],
                        "type": iface["type"],
                        "mtu": iface["mtu"],
                        "l2mtu": iface["l2mtu"],
                        "expected": iface["expected_mtu"],
                        "status": "OK" if iface["ok"] else "MISMATCH",
                        "running": "Up" if iface["running"] else "Down",
                    }
                    for iface in interfaces
                ]
            )

            if all_ok:
                click.echo("\nAll interfaces have correct MTU configuration.")
            else:
                click.echo("\nSome interfaces have incorrect MTU.", err=True)
                raise click.exceptions.Exit(1)

    except MikroTikError as e:
        raise SddcError(str(e), json_mode=jm) from e


@mikrotik.command(name="enable-snmp")
@click.pass_context
def enable_snmp(ctx):
    """Enable SNMPv3 (SHA+AES) with a source allowlist (idempotent).

    Credentials come from the age store (MIKROTIK_SNMP_V3_*). Re-running
    rotates them. Source addresses are restricted to the lab-current
    egress range from cluster-config observability.remote_prom.
    """
    jm = get_json_mode(ctx)
    from sddc.config import load_cluster_config
    from sddc.creds import get_credential

    user = get_credential("MIKROTIK_SNMP_V3_USER") or "sddcmon"
    auth = get_credential("MIKROTIK_SNMP_V3_AUTH")
    priv = get_credential("MIKROTIK_SNMP_V3_PRIV")
    if not (auth and priv):
        raise SddcError(
            "MIKROTIK_SNMP_V3_AUTH / MIKROTIK_SNMP_V3_PRIV not set - `sddc creds set` first.",
            json_mode=jm,
        )
    try:
        cfg = load_cluster_config()
        allow = (cfg.get("observability", {}).get("remote_prom", {}) or {}).get("allow_source_ranges") or [
            "10.10.1.0/24"
        ]
    except Exception:
        allow = ["10.10.1.0/24"]
    try:
        client = _get_client()
        result = client.enable_snmp_v3(user, auth, priv, addresses=",".join(allow))
        if jm:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"SNMPv3 enabled: user={result['username']} sources={result['addresses']}")
    except MikroTikError as e:
        raise SddcError(str(e), json_mode=jm) from e


@mikrotik.command()
@click.option("-o", "--output-dir", default=".", help="Directory to save backup file")
@click.pass_context
def backup(ctx, output_dir):
    """Create configuration backup via SSH export.

    Exports the full RouterOS configuration as a .rsc script file.
    """
    jm = get_json_mode(ctx)
    try:
        client = _get_client()
        result = client.create_backup(output_dir=output_dir)

        if jm:
            click.echo(json.dumps(result, indent=2))
        else:
            click.echo(f"Backup saved: {result['path']}")
            click.echo(f"Size: {result['size_bytes']:,} bytes")

    except MikroTikError as e:
        raise SddcError(str(e), json_mode=jm) from e
