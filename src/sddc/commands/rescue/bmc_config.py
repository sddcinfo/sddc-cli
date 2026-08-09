"""Rescue BMC configuration commands via in-band SUM."""

import os

import click

from sddc.commands.rescue import _ensure_sum
from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.ssh import run_ssh, scp_from, scp_to


@click.command()
@click.option("--output-dir", default=".", help="Local directory to save BMC config files.")
@pass_context
def bmc_get(nctx, output_dir):
    """Get BMC configuration from rescue node(s) via in-band SUM."""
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
        remote_file = f"/tmp/{hostname}_bmc_config.xml"

        cmd = f"sum -c GetBmcCfg --file {remote_file} 2>&1"
        click.echo(f"[{node.hostname}] Getting BMC config via in-band SUM...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if not success:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"SUM GetBmcCfg failed: {stdout.strip()} {stderr.strip()}",
                }
            )
            continue

        local_file = os.path.join(output_dir, f"{hostname}_bmc_config.xml")
        ok, err = scp_from(node.os_ip, remote_file, local_file)
        if ok:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {"message": f"BMC config saved to {local_file}", "file": local_file},
                }
            )
        else:
            results.append({"node": node.hostname, "success": False, "error": f"SCP failed: {err}"})

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@click.command()
@click.argument("config_file", type=click.Path(exists=True))
@pass_context
def bmc_set(nctx, config_file):
    """Apply BMC configuration to rescue node(s) via in-band SUM."""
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

        remote_file = "/tmp/bmc_config_apply.xml"
        ok, err = scp_to(config_file, node.os_ip, remote_file)
        if not ok:
            results.append({"node": node.hostname, "success": False, "error": f"SCP upload failed: {err}"})
            continue

        cmd = f"sum -c ChangeBmcCfg --file {remote_file} 2>&1"
        click.echo(f"[{node.hostname}] Applying BMC config via in-band SUM...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {"message": f"BMC config applied to {node.hostname}", "sum_output": stdout.strip()[-500:]},
                }
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"SUM ChangeBmcCfg failed: {stdout.strip()} {stderr.strip()}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@click.command()
@click.option("--reference", type=click.Path(exists=True), default=None, help="Reference BMC config file.")
@click.option("--output-dir", default=".", help="Directory to save fetched BMC configs.")
@click.option("--include-network", is_flag=True, help="Include network/IP settings in comparison.")
@pass_context
def bmc_compare(nctx, reference, output_dir, include_network):
    """Compare BMC configurations across rescue node(s) via in-band SUM."""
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
        remote_file = f"/tmp/{hostname}_bmc_config.xml"

        cmd = f"sum -c GetBmcCfg --file {remote_file} 2>&1"
        click.echo(f"[{node.hostname}] Fetching BMC config...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)
        if not success:
            click.echo(f"[{node.hostname}] SUM failed: {stdout.strip()}", err=True)
            continue

        success, content, stderr = run_ssh(node.os_ip, f"cat {remote_file}")
        if success:
            local_file = os.path.join(output_dir, f"{hostname}_bmc_config.xml")
            with open(local_file, "w") as f:
                f.write(content)
            configs[hostname] = content
            click.echo(f"[{node.hostname}] Config saved to {local_file}")
        else:
            click.echo(f"[{node.hostname}] Failed to read config: {stderr.strip()}", err=True)

    if not configs:
        raise SddcError("No BMC configs retrieved. Cannot compare.")

    if reference:
        with open(reference) as f:
            ref_content = f.read()
        ref_name = os.path.basename(reference)
    else:
        ref_name = list(configs.keys())[0]
        ref_content = configs[ref_name]

    click.echo(f"\n=== BMC Configuration Comparison (reference: {ref_name}) ===\n")

    from sddc.commands.bmc import BMC_SKIP_SECTIONS, BMC_SKIP_SUBSTRINGS, _parse_config_settings

    ref_settings = _parse_config_settings(ref_content)
    if not ref_settings:
        raise SddcError("Failed to parse reference config (no settings found).")

    def _should_skip_bmc(key, include_net):
        if any(sub in key for sub in BMC_SKIP_SUBSTRINGS):
            return True
        if not include_net:
            for section in BMC_SKIP_SECTIONS:
                if f"/{section}/" in key or key.startswith(f"{section}/"):
                    return True
        return False

    all_identical = True
    for hostname, content in configs.items():
        if hostname == ref_name and not reference:
            continue
        node_settings = _parse_config_settings(content)
        if not node_settings:
            click.echo(f"[{hostname}] Failed to parse BMC config (no settings found)")
            all_identical = False
            continue

        diffs = []
        all_keys = sorted(set(ref_settings.keys()) | set(node_settings.keys()))
        for key in all_keys:
            if _should_skip_bmc(key, include_network):
                continue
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
        click.echo("\nAll nodes have identical BMC configuration.")
    else:
        click.echo("\nDifferences found. Use 'rescue bmc-set' to apply a uniform config.")
        raise click.exceptions.Exit(1)


@click.command()
@pass_context
def bmc_normalize(nctx):
    """Normalize known BMC config deltas across rescue node(s) via in-band SUM.

    Reads each node's current BMC config, patches only the known delta keys
    (AD/Timeout, SNMP/UserName), and applies the result. This preserves all
    per-node network, security, and identity settings.
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    # Target values for normalization
    patches = [
        ("AD", "Timeout", "10"),
        ("SNMP", "UserName", "N.A"),
    ]

    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue
        if not _ensure_sum(node.os_ip):
            results.append({"node": node.hostname, "success": False, "error": "Failed to install SUM on rescue node"})
            continue

        remote_file = "/tmp/bmc_normalize.xml"
        click.echo(f"[{node.hostname}] Fetching current BMC config...")
        success, stdout, stderr = run_ssh(node.os_ip, f"sum -c GetBmcCfg --file {remote_file} 2>&1")
        if not success:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"GetBmcCfg failed: {stdout.strip()} {stderr.strip()}",
                }
            )
            continue

        # Build sed commands to patch each delta key in-place
        # XML format: <SECTION><KEY>VALUE</KEY></SECTION>
        sed_parts = []
        for section, key, value in patches:
            # Match <KEY>...</KEY> within the section and replace the value
            sed_parts.append(
                f"sed -i '/<{section}>/,/<\\/{section}>/s|<{key}>[^<]*</{key}>|<{key}>{value}</{key}>|' {remote_file}"
            )

        patch_cmd = " && ".join(sed_parts) + " && echo PATCH_OK"
        click.echo(f"[{node.hostname}] Patching delta keys...")
        success, stdout, _ = run_ssh(node.os_ip, patch_cmd)
        if not success or "PATCH_OK" not in stdout:
            results.append({"node": node.hostname, "success": False, "error": "Failed to patch BMC config XML"})
            continue

        click.echo(f"[{node.hostname}] Applying normalized BMC config...")
        success, stdout, stderr = run_ssh(
            node.os_ip, f"sum -c ChangeBmcCfg --file {remote_file} 2>&1 && echo NORMALIZE_OK"
        )
        if success and "NORMALIZE_OK" in stdout:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"BMC config normalized on {node.hostname}",
                        "patches": [f"{s}/{k}={v}" for s, k, v in patches],
                    },
                }
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"ChangeBmcCfg failed: {stdout.strip()[-500:]} {stderr.strip()}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)


@click.command()
@click.option("--cold", is_flag=True, help="Perform cold reset instead of warm reset.")
@pass_context
def bmc_reset(nctx, cold):
    """Reset BMC from rescue node(s) via in-band ipmitool."""
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    reset_type = "cold" if cold else "warm"
    results = []
    for node in nctx.nodes:
        if not node.os_ip:
            results.append({"node": node.hostname, "success": False, "error": "No os_ip configured"})
            continue

        cmd = f"ipmitool mc reset {reset_type} 2>&1"
        click.echo(f"[{node.hostname}] Performing BMC {reset_type} reset...")
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success:
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"BMC {reset_type} reset initiated on {node.hostname}",
                        "output": stdout.strip(),
                    },
                }
            )
        else:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"BMC reset failed: {stdout.strip()} {stderr.strip()}",
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
