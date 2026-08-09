"""sddc k3s topology - the full cluster picture for the admin console.

Where ``status`` is a one-line health summary, ``topology`` is the whole map:
every node (with capacity + GPU), every pod across all namespaces (ready /
restarts / owner / which ones hold the GPU), every service, and every Helm
release. The admin console renders this into the k3s card; the human form
(no ``--json``) prints the same data as readable tables.

GPU note: this box runs the passthrough model (no nvidia.com/gpu device plugin),
so a pod's GPU access shows up as ``runtimeClassName: nvidia``, not a resource
request. We surface that flag, not a scheduler count (see _core.py).
"""

from __future__ import annotations

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor

import click

from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed
from sddc.commands.k3s._group import k3s

# Namespaces k3s ships for its own plumbing. We still show them, but the card
# folds them under a "system" heading so the meeting-scribe workloads lead.
_SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})


@k3s.command()
@click.option("--json", "as_json", is_flag=True, help="Emit the full topology as JSON.")
def topology(as_json: bool) -> None:
    """Show the full k3s cluster topology: nodes, workloads, services, Helm.

    \b
    With ``--json``, emit one structured object for the admin console:
      state, summary, nodes[], namespaces{ns: pods[]}, services[], helm[], gpu.
    Without it, print the same data as readable tables.
    """
    topo = _collect_topology()
    if as_json:
        click.echo(json.dumps(topo))
        return
    _print_topology(topo)


# ---------------------------------------------------------------------------
# kubectl / helm plumbing
# ---------------------------------------------------------------------------


def _kubectl_json(args: list[str], timeout: int = 15) -> dict | None:
    """Run ``kubectl ... -o json`` and parse it; None on any failure."""
    try:
        result = subprocess.run(
            _sudo_if_needed(["kubectl", *args, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env_for_kubeconfig(),
        )
    except FileNotFoundError, OSError, subprocess.SubprocessError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _helm_json(args: list[str], timeout: int = 15) -> list | None:
    try:
        result = subprocess.run(
            _sudo_if_needed(["helm", *args, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_env_for_kubeconfig(),
        )
    except FileNotFoundError, OSError, subprocess.SubprocessError:
        return None
    if result.returncode != 0:
        return None
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, list) else None


# ---------------------------------------------------------------------------
# Shape helpers
# ---------------------------------------------------------------------------


def _condition_true(obj: dict, ctype: str) -> bool:
    conds = obj.get("status", {}).get("conditions", []) or []
    return any(c.get("type") == ctype and c.get("status") == "True" for c in conds)


def _node_roles(node: dict) -> list[str]:
    labels = node.get("metadata", {}).get("labels", {}) or {}
    roles = [k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/") and k.split("/", 1)[1]]
    return sorted(roles) or ["worker"]


def _node_internal_ip(node: dict) -> str:
    for addr in node.get("status", {}).get("addresses", []) or []:
        if addr.get("type") == "InternalIP":
            return addr.get("address", "?")
    return "?"


def _mem_to_gib(raw: str) -> str:
    """Render a k8s memory quantity (e.g. ``131932064Ki``) as ``NN GiB``."""
    if not raw:
        return "?"
    units = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}
    for suffix, mult in units.items():
        if raw.endswith(suffix):
            try:
                return f"{int(raw[: -len(suffix)]) * mult / 1024**3:.0f} GiB"
            except ValueError:
                return raw
    try:
        return f"{int(raw) / 1024**3:.0f} GiB"
    except ValueError:
        return raw


def _gpu_count(quantities: dict) -> int:
    for key in ("nvidia.com/gpu", "amd.com/gpu"):
        if key in quantities:
            try:
                return int(quantities[key])
            except ValueError, TypeError:
                return 0
    return 0


def _node_shape(node: dict) -> dict:
    status = node.get("status", {})
    info = status.get("nodeInfo", {})
    capacity = status.get("capacity", {}) or {}
    return {
        "name": node.get("metadata", {}).get("name", "?"),
        "ready": _condition_true(node, "Ready"),
        "roles": _node_roles(node),
        "version": info.get("kubeletVersion", "?"),
        "internal_ip": _node_internal_ip(node),
        "os": info.get("osImage", "?"),
        "kernel": info.get("kernelVersion", "?"),
        "runtime": info.get("containerRuntimeVersion", "?"),
        "arch": info.get("architecture", "?"),
        "cpu": capacity.get("cpu", "?"),
        "memory": _mem_to_gib(capacity.get("memory", "")),
        "gpu_capacity": _gpu_count(capacity),
        "created": node.get("metadata", {}).get("creationTimestamp", ""),
    }


def _pod_owner(pod: dict) -> str:
    """The controller that owns the pod (deployment/statefulset/daemonset name).

    A pod's direct owner is usually a ReplicaSet; strip the ReplicaSet hash so
    ``meeting-scribe-tts-7d9c8f`` reads as the ``meeting-scribe-tts`` workload.
    """
    refs = pod.get("metadata", {}).get("ownerReferences", []) or []
    if not refs:
        return ""
    ref = refs[0]
    name = ref.get("name", "")
    if ref.get("kind") == "ReplicaSet":
        parts = name.rsplit("-", 1)
        if len(parts) == 2 and parts[1]:
            return parts[0]
    return name


def _pod_shape(pod: dict) -> dict:
    spec = pod.get("spec", {})
    status = pod.get("status", {})
    cstats = status.get("containerStatuses", []) or []
    ready_containers = sum(1 for c in cstats if c.get("ready"))
    total_containers = len(spec.get("containers", []) or []) or len(cstats)
    restarts = sum(c.get("restartCount", 0) for c in cstats)
    images = [c.get("image", "?") for c in spec.get("containers", []) or []]
    return {
        "name": pod.get("metadata", {}).get("name", "?"),
        "namespace": pod.get("metadata", {}).get("namespace", "?"),
        "owner": _pod_owner(pod),
        "phase": status.get("phase", "?"),
        "ready": _condition_true(pod, "Ready"),
        "ready_containers": ready_containers,
        "total_containers": total_containers,
        "restarts": restarts,
        "node": spec.get("nodeName", ""),
        "gpu": spec.get("runtimeClassName") == "nvidia",
        "images": images,
        "created": pod.get("metadata", {}).get("creationTimestamp", ""),
    }


def _svc_shape(svc: dict) -> dict:
    spec = svc.get("spec", {})
    ports = []
    for p in spec.get("ports", []) or []:
        entry = str(p.get("port", "?"))
        if p.get("nodePort"):
            entry += f":{p['nodePort']}"
        if p.get("protocol") and p.get("protocol") != "TCP":
            entry += f"/{p['protocol']}"
        ports.append(entry)
    return {
        "name": svc.get("metadata", {}).get("name", "?"),
        "namespace": svc.get("metadata", {}).get("namespace", "?"),
        "type": spec.get("type", "?"),
        "cluster_ip": spec.get("clusterIP", "?"),
        "ports": ports,
    }


def _helm_shape(rel: dict) -> dict:
    return {
        "name": rel.get("name", "?"),
        "namespace": rel.get("namespace", "?"),
        "chart": rel.get("chart", "?"),
        "app_version": rel.get("app_version", ""),
        "revision": rel.get("revision", ""),
        "status": rel.get("status", "?"),
        "updated": rel.get("updated", ""),
    }


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


def _collect_topology() -> dict:
    """Gather the whole-cluster object for ``--json`` and the human view.

    ``state`` is the admin-console pill token: ``error`` when kubectl is
    unreachable, ``down`` when there are no nodes, ``ok`` when every node is
    Ready and every pod is Ready, else ``warn``.
    """
    nodes_doc = _kubectl_json(["get", "nodes"])
    if nodes_doc is None:
        return {
            "state": "error",
            "summary": "kubectl unavailable (is k3s installed and the kubeconfig readable?)",
            "nodes": [],
            "namespaces": {},
            "services": [],
            "helm": [],
            "gpu": {"capacity": 0, "in_use": 0},
            "totals": {"nodes": 0, "nodes_ready": 0, "pods": 0, "pods_ready": 0},
        }

    nodes = [_node_shape(n) for n in nodes_doc.get("items", [])]

    # pods / services / helm are three independent shell-outs (each ~100-400ms on
    # a loaded box). Nodes above is the fast-fail gate; once it succeeds, run the
    # rest concurrently so the card pays the slowest single call, not their sum.
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_pods = pool.submit(_kubectl_json, ["get", "pods", "--all-namespaces"])
        f_svc = pool.submit(_kubectl_json, ["get", "services", "--all-namespaces"])
        f_helm = pool.submit(_helm_json, ["list", "--all-namespaces"])
        pods_doc = f_pods.result() or {"items": []}
        svc_doc = f_svc.result() or {"items": []}
        helm_raw = f_helm.result() or []

    pods = [_pod_shape(p) for p in pods_doc.get("items", [])]
    namespaces: dict[str, list] = {}
    for pod in pods:
        namespaces.setdefault(pod["namespace"], []).append(pod)
    for ns_pods in namespaces.values():
        ns_pods.sort(key=lambda p: (p["owner"] or p["name"], p["name"]))

    services = [_svc_shape(s) for s in svc_doc.get("items", [])]

    helm = [_helm_shape(r) for r in helm_raw]

    nodes_ready = sum(1 for n in nodes if n["ready"])
    pods_ready = sum(1 for p in pods if p["ready"])
    # A Succeeded pod is a finished Job, not a fault: count it as done, not a
    # problem, so a completed training job does not flip the cluster to "warn".
    pods_done = sum(1 for p in pods if not p["ready"] and p["phase"] == "Succeeded")
    pods_problem = len(pods) - pods_ready - pods_done
    gpu_capacity = sum(n["gpu_capacity"] for n in nodes)
    gpu_in_use = sum(1 for p in pods if p["gpu"] and p["phase"] == "Running")

    if not nodes:
        state = "down"
    elif nodes_ready == len(nodes) and pods_problem == 0:
        state = "ok"
    else:
        state = "warn"

    summary = (
        f"{nodes_ready}/{len(nodes)} nodes Ready  -  "
        f"{pods_ready}/{len(pods)} pods Ready  -  "
        f"{len(services)} services  -  {len(helm)} Helm releases"
    )
    # Passthrough model: k8s advertises no schedulable GPUs (capacity 0), so a
    # raw "0 present" reads as "no GPU". Phrase by what is actually true.
    if gpu_capacity:
        summary += f"  -  GPU {gpu_in_use}/{gpu_capacity} allocated"
    elif gpu_in_use:
        summary += f"  -  GPU: {gpu_in_use} pod(s) attached (passthrough)"

    return {
        "state": state,
        "summary": summary,
        "nodes": nodes,
        "namespaces": namespaces,
        "services": services,
        "helm": helm,
        "gpu": {"capacity": gpu_capacity, "in_use": gpu_in_use},
        "totals": {
            "nodes": len(nodes),
            "nodes_ready": nodes_ready,
            "pods": len(pods),
            "pods_ready": pods_ready,
            "pods_done": pods_done,
            "pods_problem": pods_problem,
        },
    }


# ---------------------------------------------------------------------------
# Human (non-JSON) rendering
# ---------------------------------------------------------------------------


def _print_topology(topo: dict) -> None:
    click.echo("=== k3s topology ===\n")
    click.echo(topo["summary"] + "\n")

    click.echo("--- Nodes ---")
    if not topo["nodes"]:
        click.echo("  (no nodes)")
    for n in topo["nodes"]:
        ready = "Ready" if n["ready"] else "NotReady"
        gpu = f"  gpu={n['gpu_capacity']}" if n["gpu_capacity"] else ""
        click.echo(
            f"  {n['name']}  {ready}  {n['version']}  {n['internal_ip']}  "
            f"{n['cpu']} cpu / {n['memory']}{gpu}  [{', '.join(n['roles'])}]"
        )

    for ns in _ordered_namespaces(topo["namespaces"]):
        pods = topo["namespaces"][ns]
        click.echo(f"\n--- Pods ({ns}) ---")
        for p in pods:
            flag = " [GPU]" if p["gpu"] else ""
            restarts = f"  restarts={p['restarts']}" if p["restarts"] else ""
            click.echo(
                f"  {p['name']}  {p['phase']}  "
                f"{p['ready_containers']}/{p['total_containers']} ready{restarts}  "
                f"{p['node']}{flag}"
            )

    click.echo("\n--- Services ---")
    for s in topo["services"]:
        ports = ",".join(s["ports"]) or "-"
        click.echo(f"  {s['namespace']}/{s['name']}  {s['type']}  {s['cluster_ip']}  {ports}")

    click.echo("\n--- Helm releases ---")
    if not topo["helm"]:
        click.echo("  (none)")
    for h in topo["helm"]:
        click.echo(f"  {h['namespace']}/{h['name']}  {h['chart']}  rev {h['revision']}  {h['status']}")


def _ordered_namespaces(namespaces: dict) -> list[str]:
    """Application namespaces first (alphabetical), then the k3s system ones."""
    app = sorted(ns for ns in namespaces if ns not in _SYSTEM_NAMESPACES)
    system = sorted(ns for ns in namespaces if ns in _SYSTEM_NAMESPACES)
    return app + system
