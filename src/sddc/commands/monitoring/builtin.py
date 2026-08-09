"""Built-in ServiceMonitors, curated dashboards, alert rules, and the
cross-cluster Grafana datasource reconcile.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import click

from sddc.commands.k8s._core import _render_manifest
from sddc.config import load_cluster_config
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.kubectl import apply_stdin, kubectl_cmd

from ._core import (
    MON_NS,
    apply_secret_from_pems,
    apply_tls_secret,
    ensure_monitoring_ns,
)
from ._group import (
    DATA_DIR,
    _cluster_arg,
    _get_cluster,
    _get_config_dir,
    _kc,
    monitoring,
)


def _cfg(ctx):
    return load_cluster_config(_get_config_dir(ctx), _get_cluster(ctx))


@monitoring.command(name="deploy-exporters-builtin")
@click.pass_context
def deploy_exporters_builtin(ctx):
    """Apply built-in component ServiceMonitors (+ remote mTLS ingress).

    Every cluster: cert-manager / metallb / ingress-nginx / cilium /
    hubble. Non-default cluster also gets the Istio + DAP/NEO monitors
    and the mTLS ingress fronting its Prometheus for the central
    Grafana (server + client-CA secrets materialised from the age
    store - the wipe-safe trust channel).
    """
    config = _cfg(ctx)
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    ensure_monitoring_ns(kc)

    apply_stdin(_render_manifest(DATA_DIR / "monitoring-servicemonitors.yml", config), kubeconfig=kc)
    click.echo("Built-in ServiceMonitors applied (cert-manager/metallb/ingress-nginx/cilium/hubble)")

    if cl is None:
        click.echo("lab-current: Istio/DAP monitors + remote ingress not applicable (central Grafana lives here)")
        return

    apply_stdin(_render_manifest(DATA_DIR / "istio-servicemonitors.yml", config), kubeconfig=kc)
    apply_stdin(_render_manifest(DATA_DIR / "dap-servicemonitors.yml", config), kubeconfig=kc)
    click.echo("Istio + DAP/NEO ServiceMonitors applied")

    ca = get_credential("OBS_MTLS_CA")
    scrt = get_credential("OBS_MTLS_SERVER_CRT")
    skey = get_credential("OBS_MTLS_SERVER_KEY")
    if not (ca and scrt and skey):
        raise SddcError(
            "OBS_MTLS_* not in the age store - run `sddc monitoring mtls-pki` before "
            "deploying the non-default cluster's remote Prometheus ingress."
        )
    ok, err = apply_tls_secret("obs-mtls-server", MON_NS, scrt, skey, kc=kc)
    if not ok:
        raise SddcError(f"Failed to apply obs-mtls-server: {err.strip()}")
    ok, err = apply_secret_from_pems("obs-mtls-client-ca", MON_NS, {"ca.crt": ca}, kc=kc)
    if not ok:
        raise SddcError(f"Failed to apply obs-mtls-client-ca: {err.strip()}")
    apply_stdin(_render_manifest(DATA_DIR / "prometheus-remote-ingress.yml", config), kubeconfig=kc)
    click.echo("Remote Prometheus mTLS ingress applied (client-auth + source allowlist)")


@monitoring.command(name="dashboards")
@click.pass_context
def dashboards(ctx):
    """(Re)apply the curated Grafana dashboard ConfigMaps (lab-current).

    Only lab-current runs Grafana (one global Grafana), so the sidecar-
    discovered ConfigMap is applied there; a no-op elsewhere.
    """
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    if cl is not None:
        click.echo("Non-lab-current cluster has no Grafana - skipping dashboards (by design)")
        return
    ensure_monitoring_ns(kc)
    dash_dir = DATA_DIR / "grafana-dashboards"
    args = ["create", "configmap", "sddc-grafana-dashboards", "-n", MON_NS]
    for j in sorted(dash_dir.glob("*.json")):
        args.append(f"--from-file={j.name}={j}")
    args += ["--dry-run=client", "-o", "yaml"]
    ok, yaml_out, err = kubectl_cmd(args, timeout=20, kubeconfig=kc)
    if not ok:
        raise SddcError(f"Failed to build dashboards ConfigMap: {err.strip()}")
    # Label so the kube-prometheus-stack Grafana sidecar auto-loads it.
    yaml_out = yaml_out.replace("metadata:\n", 'metadata:\n  labels:\n    grafana_dashboard: "1"\n', 1)
    ok, _, err = apply_stdin(yaml_out, timeout=20, kubeconfig=kc)
    if not ok:
        raise SddcError(f"Failed to apply dashboards ConfigMap: {err.strip()}")
    click.echo(f"{len(list(dash_dir.glob('*.json')))} SDDC dashboards applied (sidecar-discovered)")


@monitoring.command(name="deploy-rules")
@click.pass_context
def deploy_rules(ctx):
    """Apply PrometheusRules + Alertmanager routing (runs LAST).

    Every availability rule carries a >=15m `for:` window; the receiver
    stays the "null" receiver until ALERTMANAGER_WEBHOOK_URL is set in
    the age store, then is swapped to the webhook receiver - fully
    codified, no manual edit.
    """
    config = _cfg(ctx)
    kc = _kc(ctx)
    ensure_monitoring_ns(kc)

    rules_dir = DATA_DIR / "prometheus-rules"
    for r in sorted(rules_dir.glob("*.yml")):
        ok, _, err = apply_stdin(_render_manifest(r, config), kubeconfig=kc)
        if not ok:
            raise SddcError(f"Failed to apply PrometheusRule {r.name}: {err.strip()}")
    click.echo(f"{len(list(rules_dir.glob('*.yml')))} PrometheusRule groups applied")

    ver = _alertmanagerconfig_version(kc)
    if not ver:
        click.echo(
            "NOTE: AlertmanagerConfig CRD not present - skipping Alertmanager "
            "routing (PrometheusRules applied; install kube-prometheus-stack "
            "first, then re-run `sddc monitoring deploy-rules`)."
        )
        return
    am = (DATA_DIR / "alertmanager-config.yml").read_text()
    # The AlertmanagerConfig CRD served version varies by operator
    # version across clusters (lab-current serves only v1alpha1) - pin
    # the manifest to whatever THIS cluster actually serves.
    am = am.replace("apiVersion: monitoring.coreos.com/v1\n", f"apiVersion: monitoring.coreos.com/{ver}\n", 1)
    webhook = get_credential("ALERTMANAGER_WEBHOOK_URL")
    if webhook:
        am = am.replace("__ALERTMANAGER_WEBHOOK__", webhook)
        am = am.replace('receiver: "null"\n    groupBy', "receiver: webhook\n    groupBy")
        click.echo(f"Alertmanager receiver: webhook (AlertmanagerConfig {ver})")
    else:
        am = am.replace("__ALERTMANAGER_WEBHOOK__", "http://127.0.0.1:1/disabled")
        click.echo(f"Alertmanager receiver: null (AlertmanagerConfig {ver}; set ALERTMANAGER_WEBHOOK_URL to push)")
    ok, _, err = apply_stdin(am, kubeconfig=kc)
    if not ok:
        raise SddcError(f"Failed to apply AlertmanagerConfig: {err.strip()}")
    # Bootstrap/repair noise is already covered by the rules' >=15m
    # `for:` windows + the AlertmanagerConfig inhibitRules + the default
    # null receiver - no separate deploy-window silence needed.


def _alertmanagerconfig_version(kc) -> str | None:
    """Best served AlertmanagerConfig CRD version on the target cluster.

    Operator versions differ across clusters (lab-current's older
    operator serves only v1alpha1; newer ones add v1beta1/v1). Prefer
    the most stable served version; return None if the CRD is absent.
    """
    ok, out, _ = kubectl_cmd(
        [
            "get",
            "crd",
            "alertmanagerconfigs.monitoring.coreos.com",
            "-o",
            'jsonpath={range .spec.versions[?(@.served)]}{.name}{" "}{end}',
        ],
        timeout=15,
        kubeconfig=kc,
    )
    if not ok:
        return None
    served = out.split()
    for pref in ("v1beta1", "v1", "v1alpha1"):
        if pref in served:
            return pref
    return served[0] if served else None


@monitoring.command(name="reconcile-global-grafana")
@click.pass_context
def reconcile_global_grafana(ctx):
    """Reconcile the central Grafana's per-cluster datasources (lab-current).

    Writes a sidecar-discovered Secret (grafana_datasource=1) with the
    in-cluster Prometheus plus every other cluster's Prometheus reached
    over the mTLS ingress (client cert/key/CA inline from the age
    store). A Secret - never a ConfigMap - so PEMs never touch the tree.
    """
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    if cl is not None:
        click.echo("reconcile-global-grafana only runs on lab-current (the single global Grafana)")
        return
    ensure_monitoring_ns(kc)

    datasources = [
        {
            "name": "Prometheus-lab-current",
            "type": "prometheus",
            "uid": "prometheus",
            "access": "proxy",
            "url": "http://kube-prometheus-stack-prometheus.monitoring.svc:9090",
            "isDefault": True,
        }
    ]
    ca = get_credential("OBS_MTLS_CA")
    ccrt = get_credential("OBS_MTLS_CLIENT_CRT")
    ckey = get_credential("OBS_MTLS_CLIENT_KEY")
    from sddc.config import list_clusters

    for name in list_clusters():
        cfg = load_cluster_config(cluster=name)
        host = (cfg.get("observability", {}) or {}).get("remote_prom", {}).get("host")
        if not host:
            continue
        if not (ca and ccrt and ckey):
            click.echo(f"WARNING: OBS_MTLS_* missing - skipping remote datasource for {name}")
            continue
        datasources.append(
            {
                "name": f"Prometheus-{name}",
                "type": "prometheus",
                "uid": f"prom-{name}",
                "access": "proxy",
                "url": f"https://{host}",
                "jsonData": {"tlsAuth": True, "tlsAuthWithCACert": True},
                "secureJsonData": {
                    "tlsCACert": ca,
                    "tlsClientCert": ccrt,
                    "tlsClientKey": ckey,
                },
            }
        )

    ds_yaml = json.dumps({"apiVersion": 1, "datasources": datasources}, indent=2)
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "datasources.yaml"
        p.write_text(ds_yaml)
        ok, yaml_out, err = kubectl_cmd(
            [
                "create",
                "secret",
                "generic",
                "sddc-grafana-datasources",
                "-n",
                MON_NS,
                f"--from-file=datasources.yaml={p}",
                "--dry-run=client",
                "-o",
                "yaml",
            ],
            timeout=15,
            kubeconfig=kc,
        )
    if not ok:
        raise SddcError(f"Failed to build datasources secret: {err.strip()}")
    yaml_out = yaml_out.replace("metadata:\n", 'metadata:\n  labels:\n    grafana_datasource: "1"\n', 1)
    ok, _, err = apply_stdin(yaml_out, kubeconfig=kc)
    if not ok:
        raise SddcError(f"Failed to apply datasources secret: {err.strip()}")
    click.echo(f"Central Grafana datasources reconciled ({len(datasources)} cluster(s))")
    _reconcile_grafana_admin_password(kc)


def _reconcile_grafana_admin_password(kc) -> None:
    """Ensure the live Grafana admin password == age-store value.

    Grafana only seeds the admin password from the secret on FIRST DB
    init; on an existing persistent DB it must be reset via the Grafana
    CLI. The CLI's default homepath resolves a DIFFERENT sqlite than the
    server, so the data/db path MUST be overridden to the server's
    (GF_PATHS_DATA=/var/lib/grafana, db grafana.db) or the reset is a
    silent no-op. Idempotent (resetting to the same value is harmless),
    non-fatal. Codifies what would otherwise be a manual kubectl exec.
    """
    pw = get_credential("GRAFANA_ADMIN_PASSWORD")
    if not pw:
        click.echo("WARNING: GRAFANA_ADMIN_PASSWORD not in age store - skipping admin-pw reconcile")
        return
    ok, pod, _ = kubectl_cmd(
        [
            "-n",
            MON_NS,
            "get",
            "pod",
            "-l",
            "app.kubernetes.io/name=grafana",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ],
        timeout=15,
        kubeconfig=kc,
    )
    if not ok or not pod.strip():
        click.echo("WARNING: no Grafana pod found - skipping admin-pw reconcile")
        return
    ok, _, err = kubectl_cmd(
        [
            "-n",
            MON_NS,
            "exec",
            pod.strip(),
            "-c",
            "grafana",
            "--",
            "grafana",
            "cli",
            "--homepath=/usr/share/grafana",
            "--configOverrides",
            "cfg:default.paths.data=/var/lib/grafana cfg:default.database.type=sqlite3 "
            "cfg:default.database.path=grafana.db",
            "admin",
            "reset-admin-password",
            pw,
        ],
        timeout=60,
        kubeconfig=kc,
    )
    if ok:
        click.echo("Grafana admin password reconciled to the age-store value")
    else:
        click.echo(f"WARNING: Grafana admin-pw reconcile failed (non-fatal): {err.strip()[:160]}")
