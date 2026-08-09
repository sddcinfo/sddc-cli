"""Configuration audit command."""

import os

import click

from sddc.commands.rescue import _ensure_sum
from sddc.context import pass_context
from sddc.output import SddcError
from sddc.ssh import run_ssh


@click.command()
@click.option("--output-dir", default=".", help="Directory to save audit data.")
@pass_context
def audit(nctx, output_dir):
    """Comprehensive configuration audit across rescue node(s)."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    os.makedirs(output_dir, exist_ok=True)

    from sddc.commands.bios import _parse_bios_settings
    from sddc.commands.bmc import BMC_SKIP_SECTIONS, BMC_SKIP_SUBSTRINGS, _parse_config_settings

    node_data = {}
    for node in nctx.nodes:
        if not node.os_ip:
            click.echo(f"[{node.hostname}] Skipping: no os_ip configured", err=True)
            continue
        if not _ensure_sum(node.os_ip):
            click.echo(f"[{node.hostname}] Skipping: SUM not available", err=True)
            continue

        hostname = node.os_hostname or node.hostname
        data = {"hostname": hostname}
        click.echo(f"\n[{hostname}] Collecting audit data...")

        click.echo(f"[{hostname}]   BIOS firmware info...")
        success, stdout, stderr = run_ssh(node.os_ip, "sum -c GetBIOSInfo 2>&1")
        data["bios_info"] = stdout.strip() if success else f"FAILED: {stdout.strip()}"

        click.echo(f"[{hostname}]   BMC firmware info...")
        success, stdout, stderr = run_ssh(node.os_ip, "sum -c GetBmcInfo 2>&1")
        data["bmc_info"] = stdout.strip() if success else f"FAILED: {stdout.strip()}"

        click.echo(f"[{hostname}]   BIOS configuration...")
        remote_bios = f"/tmp/{hostname}_audit_bios.xml"
        success, stdout, stderr = run_ssh(node.os_ip, f"sum -c GetCurrentBiosCfg --file {remote_bios} 2>&1")
        if success:
            ok, content, _ = run_ssh(node.os_ip, f"cat {remote_bios}")
            if ok:
                local_bios = os.path.join(output_dir, f"{hostname}_audit_bios.xml")
                with open(local_bios, "w") as f:
                    f.write(content)
                data["bios_config"] = _parse_bios_settings(content)
        if "bios_config" not in data:
            data["bios_config"] = {}

        click.echo(f"[{hostname}]   BMC configuration...")
        remote_bmc = f"/tmp/{hostname}_audit_bmc.xml"
        success, stdout, stderr = run_ssh(node.os_ip, f"sum -c GetBmcCfg --file {remote_bmc} 2>&1")
        if success:
            ok, content, _ = run_ssh(node.os_ip, f"cat {remote_bmc}")
            if ok:
                local_bmc = os.path.join(output_dir, f"{hostname}_audit_bmc.xml")
                with open(local_bmc, "w") as f:
                    f.write(content)
                data["bmc_config"] = _parse_config_settings(content)
        if "bmc_config" not in data:
            data["bmc_config"] = {}

        click.echo(f"[{hostname}]   DMI/SMBIOS info...")
        success, stdout, stderr = run_ssh(
            node.os_ip,
            "dmidecode -t bios -t system -t baseboard 2>/dev/null | "
            "grep -E 'Manufacturer|Product|Version|Serial|Release|UUID' || "
            "echo 'dmidecode not available'",
        )
        data["dmi_info"] = stdout.strip() if success else f"FAILED: {stderr.strip()}"

        node_data[hostname] = data

    if not node_data:
        raise SddcError("No nodes audited.")

    click.echo("\n" + "=" * 70)
    click.echo("  CONFIGURATION AUDIT REPORT")
    click.echo("=" * 70)

    ref_name = list(node_data.keys())[0]
    ref = node_data[ref_name]
    has_diffs = False

    click.echo("\n--- Firmware Versions ---\n")
    for hostname, data in node_data.items():
        click.echo(f"[{hostname}]")
        for line in data.get("bios_info", "").splitlines():
            line = line.strip()
            if line and not line.startswith("--") and not line.startswith("Supermicro"):
                if any(kw in line.lower() for kw in ["version", "date", "bios", "build"]):
                    click.echo(f"  BIOS: {line}")
        for line in data.get("bmc_info", "").splitlines():
            line = line.strip()
            if line and not line.startswith("--") and not line.startswith("Supermicro"):
                if any(kw in line.lower() for kw in ["version", "date", "bmc", "build", "firmware"]):
                    click.echo(f"  BMC:  {line}")

    click.echo(f"\n--- BIOS Configuration (reference: {ref_name}) ---\n")
    ref_bios = ref.get("bios_config", {})
    if ref_bios:
        bios_identical = True
        for hostname, data in node_data.items():
            if hostname == ref_name:
                continue
            node_bios = data.get("bios_config", {})
            diffs = []
            for key in sorted(set(ref_bios.keys()) | set(node_bios.keys())):
                ref_val = ref_bios.get(key, "<missing>")
                node_val = node_bios.get(key, "<missing>")
                if ref_val != node_val:
                    diffs.append(f"    {key}: {ref_val} -> {node_val}")
            if diffs:
                bios_identical = False
                has_diffs = True
                click.echo(f"  [{hostname}] {len(diffs)} difference(s):")
                for d in diffs:
                    click.echo(d)
            else:
                click.echo(f"  [{hostname}] IDENTICAL")
        if bios_identical:
            click.echo("  All nodes have identical BIOS configuration.")
    else:
        click.echo("  Could not retrieve reference BIOS config.")

    click.echo(f"\n--- BMC Configuration (reference: {ref_name}) ---\n")
    ref_bmc = ref.get("bmc_config", {})
    if ref_bmc:

        def _should_skip_bmc_audit(key):
            if any(sub in key for sub in BMC_SKIP_SUBSTRINGS):
                return True
            for section in BMC_SKIP_SECTIONS:
                if f"/{section}/" in key or key.startswith(f"{section}/"):
                    return True
            return False

        bmc_identical = True
        for hostname, data in node_data.items():
            if hostname == ref_name:
                continue
            node_bmc = data.get("bmc_config", {})
            diffs = []
            for key in sorted(set(ref_bmc.keys()) | set(node_bmc.keys())):
                if _should_skip_bmc_audit(key):
                    continue
                ref_val = ref_bmc.get(key, "<missing>")
                node_val = node_bmc.get(key, "<missing>")
                if ref_val != node_val:
                    diffs.append(f"    {key}: {ref_val} -> {node_val}")
            if diffs:
                bmc_identical = False
                has_diffs = True
                click.echo(f"  [{hostname}] {len(diffs)} difference(s):")
                for d in diffs:
                    click.echo(d)
            else:
                click.echo(f"  [{hostname}] IDENTICAL")
        if bmc_identical:
            click.echo("  All nodes have identical BMC configuration.")
    else:
        click.echo("  Could not retrieve reference BMC config.")

    click.echo("\n--- DMI/Hardware Info ---\n")
    for hostname, data in node_data.items():
        click.echo(f"  [{hostname}]")
        for line in data.get("dmi_info", "").splitlines():
            line = line.strip()
            if line and "Serial" not in line and "UUID" not in line:
                click.echo(f"    {line}")

    click.echo("\n" + "=" * 70)
    if has_diffs:
        click.echo("  RESULT: Differences found -- see above for details")
        click.echo("=" * 70)
        raise click.exceptions.Exit(1)
    else:
        click.echo("  RESULT: All nodes have identical configuration")
        click.echo("=" * 70)


@click.command()
@click.option("--product", required=True, help="DMI System Product Name to set (e.g. SYS-E200-8D).")
@pass_context
def dmi_set(nctx, product):
    """Set DMI System Product Name on rescue node(s) via in-band SUM."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    from sddc.output import print_multi_node_results

    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue
        if not _ensure_sum(node.os_ip):
            results.append({"node": node.hostname, "success": False, "error": "Failed to install SUM on rescue node"})
            continue

        click.echo(f"[{node.hostname}] Setting DMI Product Name to '{product}'...")
        cmd = (
            "sum -c GetDmiInfo --file /tmp/dmi_current.txt --overwrite 2>&1 && "
            f"sum -c EditDmiInfo --file /tmp/dmi_current.txt --shn SYPD --value '{product}' 2>&1 && "
            "sum -c ChangeDmiInfo --file /tmp/dmi_current.txt 2>&1 && "
            "echo DMI_SET_OK"
        )
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success and "DMI_SET_OK" in stdout:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"DMI Product Name set to {product} (takes effect after reboot)",
                        "output": stdout.strip()[-500:],
                    },
                }
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"DMI set failed: {stdout.strip()[-500:]} {stderr.strip()}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
