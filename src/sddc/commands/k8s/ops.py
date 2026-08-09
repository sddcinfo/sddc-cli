"""Operational k8s commands: raw kubectl passthrough, status, verify."""

import json
import os
import subprocess
from pathlib import Path

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.helm import helm_cmd, release_exists
from sddc.tools.kubectl import (
    cluster_info,
    get_pods,
    kubectl_cmd,
)

from ._group import (
    _get_cluster,
    _get_config_dir,
    k8s,
)


@k8s.command(context_settings=dict(ignore_unknown_options=True))
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def kubectl(ctx, args):
    """Run kubectl with the cluster kubeconfig.

    Pass any kubectl arguments after --.  Examples:

        sddc k8s kubectl -- get pods -A
        sddc k8s kubectl -- get namespaces
        sddc k8s kubectl -- logs -n monitoring deploy/prometheus
    """
    kubeconfig = Path(__file__).parent.parent.parent.parent.parent / "build" / "talos-configs" / "kubeconfig"
    if not kubeconfig.exists():
        raise SddcError(f"kubeconfig not found at {kubeconfig}")

    env = dict(os.environ, KUBECONFIG=str(kubeconfig))
    try:
        result = subprocess.run(
            ["kubectl"] + list(args),
            env=env,
        )
        raise click.exceptions.Exit(result.returncode)
    except FileNotFoundError as e:
        raise SddcError("kubectl not found in PATH") from e


@k8s.command()
@click.pass_context
def status(ctx):
    """Show Kubernetes cluster and application status."""
    click.echo("=== Kubernetes Status ===\n")

    # Nodes
    click.echo("Nodes:")
    ok, stdout, _ = kubectl_cmd(["get", "nodes", "-o", "wide"], timeout=10)
    if ok:
        click.echo(stdout)
    else:
        click.echo("  kubectl not available or cluster not accessible")
        return

    # System pods
    click.echo("System Pods (non-Running):")
    ok, stdout, _ = kubectl_cmd(
        [
            "get",
            "pods",
            "-A",
            "--field-selector=status.phase!=Running,status.phase!=Succeeded",
        ],
        timeout=10,
    )
    if ok:
        click.echo(stdout if stdout.strip() else "  All pods Running/Succeeded")

    # LoadBalancer services
    click.echo("LoadBalancer Services:")
    ok, stdout, _ = kubectl_cmd(
        [
            "get",
            "svc",
            "-A",
            "--field-selector=spec.type=LoadBalancer",
        ],
        timeout=10,
    )
    if ok:
        click.echo(stdout)

    # StorageClasses
    click.echo("StorageClasses:")
    ok, stdout, _ = kubectl_cmd(["get", "sc"], timeout=10)
    if ok:
        click.echo(stdout)

    # Helm releases
    click.echo("Helm Releases:")
    ok, stdout, _ = helm_cmd(["list", "-A"], timeout=10)
    if ok:
        click.echo(stdout)

    config_dir = _get_config_dir(ctx)
    try:
        config = load_cluster_config(config_dir, _get_cluster(ctx))
        domain = config.get("cluster", {}).get("domain", "sddc.info")
    except Exception:
        domain = "sddc.info"
    click.echo("\nAccess URLs:")
    click.echo(f"  ArgoCD:       http://argocd.apps.{domain}")
    click.echo(f"  Grafana:      http://grafana.apps.{domain}")
    click.echo(f"  Prometheus:   http://prometheus.apps.{domain}")
    click.echo(f"  AlertManager: http://alertmanager.apps.{domain}")


@k8s.command()
@click.pass_context
def verify(ctx):
    """Verify Kubernetes application stack health."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    failures = 0

    click.echo("=== Kubernetes Application Stack Verification ===\n")

    # 1. K8s API
    click.echo("1. Kubernetes API:")
    ok, _, stderr = cluster_info()
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] kubectl cluster-info")
    if not ok:
        click.echo(f"         {stderr.strip()[:200]}")
        failures += 1

    # 2. Nodes Ready
    click.echo("\n2. Node Status:")
    ok, stdout, _ = kubectl_cmd(["get", "nodes", "-o", "json"], timeout=10)
    if ok:
        nodes_data = json.loads(stdout)
        all_vms = config["vms"]["control_plane"] + config["vms"]["workers"]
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
            click.echo(f"  [{'PASS' if ready else 'FAIL'}] {name}: {'Ready' if ready else 'NotReady'}")
            if not ready:
                failures += 1
    else:
        click.echo("  [FAIL] Cannot query nodes")
        failures += 1

    # 3. CNI (Cilium)
    click.echo("\n3. Cilium CNI:")
    ok = release_exists("cilium", "kube-system")
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] Cilium Helm release")
    if not ok:
        failures += 1

    # 4. MetalLB
    click.echo("\n4. MetalLB:")
    ok = release_exists("metallb", "metallb-system")
    click.echo(f"  [{'PASS' if ok else 'FAIL'}] MetalLB Helm release")
    if not ok:
        failures += 1

    # 5. ArgoCD
    click.echo("\n5. ArgoCD:")
    ok, stdout, _ = get_pods(namespace="argocd")
    if ok:
        pods = json.loads(stdout) if isinstance(stdout, str) else stdout
        items = pods.get("items", [])
        running = sum(1 for p in items if p.get("status", {}).get("phase") == "Running")
        ok = running > 0
        click.echo(f"  [{'PASS' if ok else 'FAIL'}] ArgoCD pods: {running} running")
        if not ok:
            failures += 1
    else:
        click.echo("  [FAIL] Cannot query ArgoCD pods")
        failures += 1

    # 6. Ingress Controller
    click.echo("\n6. NGINX Ingress:")
    ok, stdout, _ = get_pods(namespace="ingress-nginx")
    if ok:
        pods = json.loads(stdout) if isinstance(stdout, str) else stdout
        items = pods.get("items", [])
        running = sum(1 for p in items if p.get("status", {}).get("phase") == "Running")
        ok = running > 0
        click.echo(f"  [{'PASS' if ok else 'FAIL'}] Ingress Controller pods: {running} running")
        if not ok:
            failures += 1
    else:
        click.echo("  [FAIL] Cannot query ingress pods")
        failures += 1

    # 7. Piraeus/Linstor CSI
    click.echo("\n7. Piraeus Storage:")
    ok, stdout, _ = kubectl_cmd(["get", "sc", "-o", "json"], timeout=10)
    if ok:
        scs = json.loads(stdout)
        linstor_sc = any(sc.get("provisioner", "") == "linstor.csi.linbit.com" for sc in scs.get("items", []))
        click.echo(f"  [{'PASS' if linstor_sc else 'FAIL'}] Linstor StorageClass exists")
        if not linstor_sc:
            failures += 1
    else:
        click.echo("  [FAIL] Cannot query StorageClasses")
        failures += 1

    # 8. Monitoring
    click.echo("\n8. Monitoring:")
    ok, stdout, _ = get_pods(namespace="monitoring")
    if ok:
        pods = json.loads(stdout) if isinstance(stdout, str) else stdout
        items = pods.get("items", [])
        running = sum(1 for p in items if p.get("status", {}).get("phase") in ("Running", "Succeeded"))
        click.echo(f"  [{'PASS' if running > 0 else 'FAIL'}] Monitoring pods: {running} running")
        if running == 0:
            failures += 1
    else:
        click.echo("  [FAIL] Cannot query monitoring pods")
        failures += 1

    click.echo(f"\n{'=' * 40}")
    if failures == 0:
        click.echo("All checks passed")
    else:
        click.echo(f"{failures} check(s) failed")
        raise click.exceptions.Exit(1)
