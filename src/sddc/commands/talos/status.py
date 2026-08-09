"""Talos cluster introspection: destroy, status, verify."""

import json
import subprocess

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.incus import incus_cmd
from sddc.tools.talosctl import health, version

from ._group import _get_cluster, _get_config_dir, talos


@talos.command()
@click.option("--confirm", is_flag=True, help="Required: actually destroy the VMs.")
@click.pass_context
def destroy(ctx, confirm):
    """Destroy all Incus VMs of the selected cluster (DESTRUCTIVE).

    \b
    Only the VMs named in the selected cluster's config are removed -
    `--cluster dap-staging` never touches lab-current and vice-versa.
    Requires --confirm. Used at Phase 6 cutover to reclaim the old
    cluster once DAP is validated on the parallel one.
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]
    names = [vm["name"] for vm in all_vms]
    sel = _get_cluster(ctx) or "default"

    if not confirm:
        click.echo(f"Would destroy {len(names)} VM(s) of cluster '{sel}':")
        for n in names:
            click.echo(f"  - {n}")
        raise SddcError("Refusing to destroy without --confirm.")

    click.echo(f"Destroying {len(names)} VM(s) of cluster '{sel}'...")
    failures = []
    for name in names:
        ok, stdout, _ = incus_cmd(["list", "--format", "json", name], timeout=10)
        if ok and not json.loads(stdout):
            click.echo(f"  {name}: not present - skipping")
            continue
        ok, _, stderr = incus_cmd(["delete", name, "--force"], timeout=60)
        if ok:
            click.echo(f"  {name}: destroyed")
        else:
            failures.append((name, stderr.strip()[:200]))
            click.echo(f"  {name}: FAILED - {stderr.strip()[:200]}")

    if failures:
        raise SddcError(f"{len(failures)} VM(s) failed to destroy.")
    click.echo(f"\nCluster '{sel}' VMs destroyed ({len(names)}).")


@talos.command()
@click.pass_context
def status(ctx):
    """Show Talos VM and cluster status."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]

    # Show Incus VM status
    click.echo("Talos VMs:")
    ok, stdout, _ = incus_cmd(["list", "--format", "json"], timeout=10)
    if ok:
        instances = json.loads(stdout)
        vm_names = {vm["name"] for vm in all_vms}
        for inst in instances:
            name = inst.get("name", "")
            if name in vm_names:
                vm_status = inst.get("status", "unknown")
                location = inst.get("location", "unknown")
                click.echo(f"  {name}: {vm_status} (on {location})")

    # Show Talos version on first CP
    click.echo("\nTalos API:")
    first_cp_ip = config["vms"]["control_plane"][0]["ip"]
    ok, stdout, _ = version(first_cp_ip)
    if ok:
        click.echo(f"  First CP reachable: {stdout.strip()[:100]}")
    else:
        click.echo("  First CP not reachable")

    # Show K8s node status
    click.echo("\nKubernetes Nodes:")
    result = subprocess.run(
        ["kubectl", "get", "nodes", "-o", "wide"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode == 0:
        click.echo(result.stdout)
    else:
        click.echo("  kubectl not available or cluster not bootstrapped")


@talos.command()
@click.pass_context
def verify(ctx):
    """Verify Talos VMs and Kubernetes cluster health."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]
    cp_nodes = config["vms"]["control_plane"]
    failures = 0

    click.echo("=== Kubernetes Cluster Verification ===\n")

    # 1. VM Status
    click.echo("1. Incus VM Status:")
    ok, stdout, _ = incus_cmd(["list", "--format", "json"], timeout=10)
    if ok:
        instances = json.loads(stdout)
        vm_names = {vm["name"] for vm in all_vms}
        found = {}
        for inst in instances:
            name = inst.get("name", "")
            if name in vm_names:
                found[name] = inst.get("status", "unknown")

        for vm in all_vms:
            name = vm["name"]
            vm_status = found.get(name, "NOT FOUND")
            ok = vm_status == "Running"
            click.echo(f"  [{'PASS' if ok else 'FAIL'}] {name}: {vm_status} (host: {vm['host']})")
            if not ok:
                failures += 1
    else:
        click.echo("  [FAIL] Cannot query Incus")
        failures += 1

    # 2. Talos Health
    click.echo("\n2. Talos Health:")
    cp_ips = [n["ip"] for n in cp_nodes]
    ok, _, stderr = health(cp_ips, cp_ips, wait_timeout="10s")
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] Talos cluster health")
    if not ok:
        click.echo(f"         {stderr.strip()[:200]}")
        failures += 1

    # 3. K8s API
    click.echo("\n3. Kubernetes API:")
    vip = config["kubernetes"]["vip"]
    result = subprocess.run(
        ["kubectl", "cluster-info"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    ok = result.returncode == 0
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] K8s API at {vip}:6443")
    if not ok:
        failures += 1

    # 4. K8s Nodes
    click.echo("\n4. Kubernetes Nodes:")
    result = subprocess.run(
        ["kubectl", "get", "nodes", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode == 0:
        nodes_data = json.loads(result.stdout)
        expected = len(all_vms)
        actual = len(nodes_data.get("items", []))
        ok = actual == expected
        click.echo(f"  [{'PASS' if ok else 'FAIL'}] Node count: {actual}/{expected}")
        if not ok:
            failures += 1

        for node in nodes_data.get("items", []):
            name = node["metadata"]["name"]
            conditions = node.get("status", {}).get("conditions", [])
            ready = any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)
            roles = []
            for label in node["metadata"].get("labels", {}):
                if "control-plane" in label:
                    roles.append("control-plane")
            role_str = ",".join(roles) if roles else "worker"
            ok = ready
            click.echo(f"  [{'PASS' if ok else 'FAIL'}] {name} ({role_str}): {'Ready' if ready else 'NotReady'}")
            if not ok:
                failures += 1
    else:
        click.echo("  [FAIL] kubectl not available")
        failures += 1

    # 5. System Pods
    click.echo("\n5. System Pods:")
    result = subprocess.run(
        ["kubectl", "get", "pods", "-n", "kube-system", "-o", "json"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode == 0:
        pods = json.loads(result.stdout)
        for pod in pods.get("items", []):
            name = pod["metadata"]["name"]
            phase = pod.get("status", {}).get("phase", "unknown")
            ok = phase in ("Running", "Succeeded")
            click.echo(f"  [{'PASS' if ok else 'FAIL'}] {name}: {phase}")
            if not ok:
                failures += 1
    else:
        click.echo("  [FAIL] Cannot query kube-system pods")
        failures += 1

    click.echo(f"\n{'=' * 40}")
    if failures == 0:
        click.echo("All checks passed")
    else:
        click.echo(f"{failures} check(s) failed")
        raise click.exceptions.Exit(1)
