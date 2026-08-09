"""deploy-stack + wait-stack-ready.

lab-current: the existing ArgoCD Application (GitOps authoritative -
never direct-Helm the live cluster). Non-default cluster: an always-run
`helm upgrade --install` (full reconcile every invocation; release_exists
only informs messaging, never gates Helm). A blocking readiness gate
then runs before any dependent step.
"""

from __future__ import annotations

import tempfile
import time

import click

from sddc.config import load_cluster_config, load_nodes
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.helm import helm_cmd, release_exists, repo_add, repo_update
from sddc.tools.kubectl import apply_stdin, kubectl_cmd, wait_for_pods_ready

from ._core import MON_NS, PROM_CRDS, ensure_monitoring_ns
from ._group import (
    DATA_DIR,
    _cluster_arg,
    _get_cluster,
    _get_config_dir,
    _kc,
    monitoring,
)

KPS_VERSION = "65.8.1"
KPS_REPO = "https://prometheus-community.github.io/helm-charts"


@monitoring.command(name="deploy-stack")
@click.pass_context
def deploy_stack(ctx):
    """Deploy kube-prometheus-stack for the target cluster (idempotent).

    Default/lab-current: apply the ArgoCD Application (unchanged GitOps).
    Non-default: always-run `helm upgrade --install` with the shared,
    rendered values file (grafana disabled - one global Grafana lives on
    lab-current).
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)

    click.echo("--- Deploying kube-prometheus-stack ---")
    ensure_monitoring_ns(kc)

    if cl is None:
        # lab-current - ArgoCD Application path (authoritative, untouched).
        from sddc.commands.k8s._core import _render_manifest

        nodes = load_nodes(config_dir)
        manifest_path = DATA_DIR / "kube-prometheus-stack.yml"
        manifest = _render_manifest(manifest_path, config, nodes)
        grafana_pw = get_credential("GRAFANA_ADMIN_PASSWORD")
        if not grafana_pw:
            raise SddcError(
                "GRAFANA_ADMIN_PASSWORD not in the age store - set it with "
                "`sddc creds set` before deploying the lab-current stack."
            )
        escaped = grafana_pw.replace("\\", "\\\\").replace('"', '\\"')
        manifest = manifest.replace("__GRAFANA_ADMIN_PASSWORD__", escaped)
        ok, _, stderr = apply_stdin(manifest, kubeconfig=kc)
        if not ok:
            raise SddcError(f"Failed to apply kube-prometheus-stack Application: {stderr.strip()}")
        click.echo("kube-prometheus-stack applied (ArgoCD Application)")
        return

    # Non-default cluster - structurally cannot Helm-install onto the
    # live cluster (cl is not None ⇒ isolated kubeconfig).
    assert kc is not None, "non-default cluster must have an isolated kubeconfig"
    from sddc.tools.k8s import render_manifest

    values_text = render_manifest(DATA_DIR / "kube-prometheus-stack.values.yml", config)
    repo_add("prometheus-community", KPS_REPO)
    repo_update()
    if release_exists("kube-prometheus-stack", MON_NS, kubeconfig=kc):
        click.echo("kube-prometheus-stack release present - reconciling (helm upgrade)")
    else:
        click.echo("kube-prometheus-stack not present - installing")
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=True) as vf:
        vf.write(values_text)
        vf.flush()
        ok, _, stderr = helm_cmd(
            [
                "upgrade",
                "--install",
                "kube-prometheus-stack",
                "prometheus-community/kube-prometheus-stack",
                "--namespace",
                MON_NS,
                "--create-namespace",
                "--version",
                KPS_VERSION,
                "-f",
                vf.name,
            ],
            timeout=900,
            kubeconfig=kc,
        )
    if not ok:
        raise SddcError(f"kube-prometheus-stack Helm upgrade failed: {stderr.strip()}")
    click.echo("kube-prometheus-stack reconciled (Helm)")


@monitoring.command(name="wait-stack-ready")
@click.option("--timeout", default=600, show_default=True, help="Overall readiness timeout (s).")
@click.pass_context
def wait_stack_ready(ctx, timeout):
    """Block until the stack is usable before any dependent step runs.

    lab-current: poll the ArgoCD Application to Synced+Healthy. Every
    cluster: CRDs Established, then operator/Prometheus/Alertmanager
    (and Grafana only on lab-current) pods Ready.
    """
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    deadline = time.time() + timeout

    if cl is None:
        click.echo("Waiting for ArgoCD kube-prometheus-stack Application to be Synced+Healthy...")
        while time.time() < deadline:
            ok, sync, _ = kubectl_cmd(
                [
                    "-n",
                    "argocd",
                    "get",
                    "application",
                    "kube-prometheus-stack",
                    "-o",
                    "jsonpath={.status.sync.status}",
                ],
                timeout=15,
                kubeconfig=kc,
            )
            ok2, health, _ = kubectl_cmd(
                [
                    "-n",
                    "argocd",
                    "get",
                    "application",
                    "kube-prometheus-stack",
                    "-o",
                    "jsonpath={.status.health.status}",
                ],
                timeout=15,
                kubeconfig=kc,
            )
            if ok and ok2 and sync.strip() == "Synced" and health.strip() == "Healthy":
                click.echo("ArgoCD Application Synced+Healthy")
                break
            time.sleep(10)
        else:
            raise SddcError("kube-prometheus-stack Application did not reach Synced+Healthy in time")

    click.echo("Waiting for prometheus-operator CRDs to be Established...")
    for crd in PROM_CRDS:
        remaining = max(15, int(deadline - time.time()))
        ok, _, stderr = kubectl_cmd(
            ["wait", "--for", "condition=established", f"crd/{crd}", f"--timeout={remaining}s"],
            timeout=remaining + 15,
            kubeconfig=kc,
        )
        if not ok:
            raise SddcError(f"CRD {crd} not Established: {stderr.strip()}")

    click.echo("Waiting for monitoring pods to be Ready...")
    remaining = max(30, int(deadline - time.time()))
    if not wait_for_pods_ready(MON_NS, timeout=remaining, kubeconfig=kc):
        raise SddcError(f"{MON_NS} pods not all Ready before the readiness deadline")
    click.echo("kube-prometheus-stack is ready")
