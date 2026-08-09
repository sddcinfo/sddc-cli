"""sddc k3s status - k8s cluster health summary."""

from __future__ import annotations

import subprocess

import click

from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _env_for_kubeconfig,
    _sudo_if_needed,
)
from sddc.commands.k3s._group import k3s


@k3s.command()
@click.option("--json", "as_json", is_flag=True, help="Emit a machine-readable status object.")
def status(as_json: bool) -> None:
    """Show k8s cluster health summary.

    \b
    Displays:
      - k3s node status
      - meeting-scribe pod status (all namespaces)
      - meeting-scribe service status
      - Helm release status

    With ``--json``, emit a structured object (state/nodes/pods/services/helm +
    a one-line text summary) for the admin console and other tooling.
    """
    if as_json:
        import json as _json

        click.echo(_json.dumps(_collect_status()))
        return

    click.echo("=== k3s status ===\n")

    # Node status.
    click.echo("--- Nodes ---")
    _run_kubectl(["get", "nodes", "-o", "wide"])

    # Pod status.
    click.echo(f"\n--- Pods ({K3S_NAMESPACE}) ---")
    _run_kubectl(["get", "pods", "-n", K3S_NAMESPACE, "-o", "wide"])

    # Service status.
    click.echo(f"\n--- Services ({K3S_NAMESPACE}) ---")
    _run_kubectl(["get", "services", "-n", K3S_NAMESPACE])

    # Helm release.
    click.echo(f"\n--- Helm Release ({K3S_RELEASE}) ---")
    _run_helm(["list", "-n", K3S_NAMESPACE])

    # Summary.
    click.echo("\n--- Summary ---")
    _print_pod_summary()


def _kubectl_json(args: list[str]) -> dict | None:
    """Run ``kubectl ... -o json`` and parse it; None on any failure."""
    import json

    try:
        result = subprocess.run(
            _sudo_if_needed(["kubectl"] + args + ["-o", "json"]),
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
    except FileNotFoundError, OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _node_ready(node: dict) -> bool:
    conds = node.get("status", {}).get("conditions", [])
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)


def _pod_ready(pod: dict) -> bool:
    status = pod.get("status", {})
    if status.get("phase") != "Running":
        return False
    conds = status.get("conditions", [])
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conds)


def _collect_status() -> dict:
    """Gather a structured cluster-health object for ``--json`` consumers.

    ``state`` is the admin-console pill token: ``error`` when kubectl is
    unreachable, ``down`` when the cluster has no nodes, ``ok`` when every node
    is Ready and every pod Running/Ready, else ``warn``.
    """
    nodes_doc = _kubectl_json(["get", "nodes"])
    if nodes_doc is None:
        return {
            "state": "error",
            "text": "kubectl unavailable",
            "nodes": [],
            "pods": {"running": 0, "total": 0},
            "services": [],
            "helm": None,
        }

    nodes = []
    for n in nodes_doc.get("items", []):
        nodes.append(
            {
                "name": n.get("metadata", {}).get("name", "?"),
                "ready": _node_ready(n),
                "version": n.get("status", {}).get("nodeInfo", {}).get("kubeletVersion", "?"),
            }
        )

    pods_doc = _kubectl_json(["get", "pods", "-n", K3S_NAMESPACE]) or {"items": []}
    pod_items = pods_doc.get("items", [])
    running = sum(1 for p in pod_items if _pod_ready(p))
    total = len(pod_items)

    svc_doc = _kubectl_json(["get", "services", "-n", K3S_NAMESPACE]) or {"items": []}
    services = [
        {
            "name": s.get("metadata", {}).get("name", "?"),
            "type": s.get("spec", {}).get("type", "?"),
            "cluster_ip": s.get("spec", {}).get("clusterIP", "?"),
        }
        for s in svc_doc.get("items", [])
    ]

    helm = _helm_release()

    nodes_ready = bool(nodes) and all(n["ready"] for n in nodes)
    pods_ok = total == 0 or running == total
    if not nodes:
        state = "down"
    elif nodes_ready and pods_ok:
        state = "ok"
    else:
        state = "warn"

    ready_nodes = sum(1 for n in nodes if n["ready"])
    text = (
        f"nodes: {ready_nodes}/{len(nodes)} Ready  -  "
        f"pods ({K3S_NAMESPACE}): {running}/{total} Ready  -  "
        f"services: {len(services)}" + (f"  -  helm: {helm['status']}" if helm else "")
    )
    return {
        "state": state,
        "text": text,
        "nodes": nodes,
        "pods": {"running": running, "total": total},
        "services": services,
        "helm": helm,
    }


def _helm_release() -> dict | None:
    import json

    try:
        result = subprocess.run(
            _sudo_if_needed(["helm", "list", "-n", K3S_NAMESPACE, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
    except FileNotFoundError, OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    try:
        releases = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    for rel in releases:
        if rel.get("name") == K3S_RELEASE:
            return {"release": rel.get("name"), "status": rel.get("status", "?")}
    return None


def _run_kubectl(args: list[str]) -> None:
    """Run a kubectl command and print output."""
    try:
        result = subprocess.run(
            _sudo_if_needed(["kubectl"] + args),
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
        if result.returncode == 0:
            click.echo(result.stdout.strip())
        else:
            click.echo(f"  (kubectl failed: {result.stderr[:100]})")
    except FileNotFoundError:
        click.echo("  kubectl not found")
    except subprocess.TimeoutExpired:
        click.echo("  kubectl timed out")


def _run_helm(args: list[str]) -> None:
    """Run a helm command and print output."""
    try:
        result = subprocess.run(
            _sudo_if_needed(["helm"] + args),
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
        if result.returncode == 0:
            click.echo(result.stdout.strip())
        else:
            click.echo(f"  (helm failed: {result.stderr[:100]})")
    except FileNotFoundError:
        click.echo("  helm not found")
    except subprocess.TimeoutExpired:
        click.echo("  helm timed out")


def _print_pod_summary() -> None:
    """Print a summary of pod statuses."""
    import json

    try:
        result = subprocess.run(
            _sudo_if_needed(["kubectl", "get", "pods", "-n", K3S_NAMESPACE, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
        if result.returncode != 0:
            return

        data = json.loads(result.stdout)
        items = data.get("items", [])
        if not items:
            click.echo("  (no pods found)")
            return

        running = sum(
            1
            for p in items
            if p.get("status", {}).get("phase") == "Running"
            and all(
                c.get("status") == "True" for c in p.get("status", {}).get("conditions", []) if c.get("type") == "Ready"
            )
        )
        total = len(items)
        click.echo(f"  Pods: {running}/{total} Ready")

        # Restart counts.
        for pod in items:
            name = pod["metadata"]["name"]
            restarts = 0
            for cs in pod.get("status", {}).get("containerStatuses", []):
                restarts += cs.get("restartCount", 0)
            if restarts > 0:
                click.echo(f"    {name}: {restarts} restart(s)")

    except json.JSONDecodeError, KeyError, FileNotFoundError, subprocess.TimeoutExpired:
        click.echo("  (unable to parse pod status)")
