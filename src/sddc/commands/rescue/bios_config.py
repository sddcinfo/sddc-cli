"""Rescue BIOS configuration commands via in-band SUM."""

import os

import click

from sddc.commands.rescue import _ensure_sum
from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.ssh import run_ssh, scp_from, scp_to


@click.command()
@click.option("--output-dir", default=".", help="Local directory to save BIOS config XML files.")
@pass_context
def bios_get(nctx, output_dir):
    """Get BIOS configuration from rescue node(s) via in-band SUM."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    os.makedirs(output_dir, exist_ok=True)
    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue
        if not _ensure_sum(node.os_ip):
            results.append({"node": node.hostname, "success": False, "error": "Failed to install SUM on rescue node"})
            continue

        hostname = node.os_hostname or node.hostname
        remote_file = f"/tmp/{hostname}_bios_config.xml"

        cmd = f"sum -c GetCurrentBiosCfg --file {remote_file} 2>&1"
        click.echo(f"[{node.hostname}] Getting BIOS config via in-band SUM...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if not success:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"SUM GetCurrentBiosCfg failed: {stdout.strip()} {stderr.strip()}",
                }
            )
            continue

        local_file = os.path.join(output_dir, f"{hostname}_bios_config.xml")
        ok, err = scp_from(node.os_ip, remote_file, local_file)
        if ok:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {"message": f"BIOS config saved to {local_file}", "file": local_file},
                }
            )
        else:
            results.append({"node": node.hostname, "success": False, "error": f"SCP failed: {err}"})

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@click.command()
@click.argument("config_file", type=click.Path(exists=True))
@click.option("--reboot", is_flag=True, help="Reboot after applying BIOS config.")
@pass_context
def bios_set(nctx, config_file, reboot):
    """Apply BIOS configuration to rescue node(s) via in-band SUM."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue
        if not _ensure_sum(node.os_ip):
            results.append({"node": node.hostname, "success": False, "error": "Failed to install SUM on rescue node"})
            continue

        remote_file = "/tmp/bios_config_apply.xml"
        ok, err = scp_to(config_file, node.os_ip, remote_file)
        if not ok:
            results.append({"node": node.hostname, "success": False, "error": f"SCP upload failed: {err}"})
            continue

        cmd = f"sum -c ChangeBiosCfg --file {remote_file} --skip_unknown 2>&1"
        click.echo(f"[{node.hostname}] Applying BIOS config via in-band SUM...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success:
            msg = f"BIOS config applied to {node.hostname}"
            if reboot:
                run_ssh(node.os_ip, "reboot")
                msg += " (reboot initiated)"
            else:
                msg += " (reboot required for changes to take effect)"
            results.append(
                {"node": node.hostname, "success": True, "data": {"message": msg, "sum_output": stdout.strip()[-500:]}}
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"SUM ChangeBiosCfg failed: {stdout.strip()} {stderr.strip()}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@click.command()
@click.option(
    "--reference", type=click.Path(exists=True), default=None, help="Reference BIOS config XML to compare against."
)
@click.option("--output-dir", default=".", help="Directory to save fetched BIOS configs.")
@pass_context
def bios_compare(nctx, reference, output_dir):
    """Compare BIOS configurations across rescue node(s)."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    os.makedirs(output_dir, exist_ok=True)
    configs = {}
    for node in nctx.nodes:
        if not node.os_ip:
            click.echo(f"[{node.hostname}] Skipping: no os_ip configured", err=True)
            continue
        if not _ensure_sum(node.os_ip):
            click.echo(f"[{node.hostname}] Skipping: SUM not available", err=True)
            continue

        hostname = node.os_hostname or node.hostname
        remote_file = f"/tmp/{hostname}_bios_config.xml"

        cmd = f"sum -c GetCurrentBiosCfg --file {remote_file} 2>&1"
        click.echo(f"[{node.hostname}] Fetching BIOS config...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if not success:
            click.echo(f"[{node.hostname}] SUM failed: {stdout.strip()}", err=True)
            continue

        success, content, stderr = run_ssh(node.os_ip, f"cat {remote_file}")
        if success:
            local_file = os.path.join(output_dir, f"{hostname}_bios_config.xml")
            with open(local_file, "w") as f:
                f.write(content)
            configs[hostname] = content
            click.echo(f"[{node.hostname}] Config saved to {local_file}")
        else:
            click.echo(f"[{node.hostname}] Failed to read config: {stderr.strip()}", err=True)

    if not configs:
        raise SddcError("No BIOS configs retrieved. Cannot compare.")

    if reference:
        with open(reference) as f:
            ref_content = f.read()
        ref_name = os.path.basename(reference)
    else:
        ref_name = list(configs.keys())[0]
        ref_content = configs[ref_name]

    click.echo(f"\n=== BIOS Configuration Comparison (reference: {ref_name}) ===\n")

    import xml.etree.ElementTree as ET

    try:
        ref_tree = ET.fromstring(ref_content)
    except ET.ParseError as e:
        raise SddcError(str(e)) from e

    ref_settings = {}
    for elem in ref_tree.iter():
        name = elem.get("name", "")
        value = elem.get("selectedOption", elem.get("numericValue", ""))
        if name and value:
            ref_settings[name] = value

    all_identical = True
    for hostname, content in configs.items():
        if hostname == ref_name and not reference:
            continue
        try:
            tree = ET.fromstring(content)
        except ET.ParseError:
            click.echo(f"[{hostname}] Failed to parse BIOS config XML")
            all_identical = False
            continue

        node_settings = {}
        for elem in tree.iter():
            name = elem.get("name", "")
            value = elem.get("selectedOption", elem.get("numericValue", ""))
            if name and value:
                node_settings[name] = value

        diffs = []
        for key in sorted(set(ref_settings.keys()) | set(node_settings.keys())):
            ref_val = ref_settings.get(key, "<missing>")
            node_val = node_settings.get(key, "<missing>")
            if ref_val != node_val:
                diffs.append(f"  {key}: {ref_val} -> {node_val}")

        if diffs:
            all_identical = False
            click.echo(f"[{hostname}] {len(diffs)} difference(s) vs {ref_name}:")
            for d in diffs:
                click.echo(d)
            click.echo("")
        else:
            click.echo(f"[{hostname}] IDENTICAL to {ref_name}")

    if all_identical:
        click.echo("\nAll nodes have identical BIOS configuration.")
    else:
        click.echo("\nDifferences found. Use 'rescue bios-set' to apply a uniform config.")
        raise click.exceptions.Exit(1)
