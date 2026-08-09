"""verify - evidence-based behavioral gate (kube-apiserver proxy).

No dependency on curl/wget inside vendor images, no port-forward, no
LB/DNS: every Prometheus/Grafana/Alertmanager API call goes through
`kubectl get|create --raw .../services/<svc>:<port>/proxy/...`.
"""

from __future__ import annotations

import time

import click

from sddc.output import SddcError
from sddc.tools.kubectl import kubectl_cmd

from ._core import (
    ALERTMANAGER_PORT,
    ALERTMANAGER_SVC,
    GRAFANA_PORT,
    GRAFANA_SVC,
    MON_NS,
    PROM_PORT,
    PROM_SVC,
    proxy_get,
)
from ._group import _cluster_arg, _kc, monitoring


def _fail(failures: list[str], msg: str) -> None:
    click.echo(f"  FAIL: {msg}")
    failures.append(msg)


@monitoring.command(name="verify")
@click.option("--fault-test", is_flag=True, help="P6: force a fault and assert the alert fires, then restore.")
@click.pass_context
def verify(ctx, fault_test):
    """Assert the stack is actually healthy (raises on any failure)."""
    cl = _cluster_arg(ctx)
    kc = _kc(ctx)
    failures: list[str] = []

    click.echo("=== Prometheus targets ===")
    ok, data, raw = proxy_get(PROM_SVC, PROM_PORT, "api/v1/targets?state=active", kc=kc, timeout=30)
    if not ok or not data:
        _fail(failures, f"could not query Prometheus targets ({(raw or '')[:160]})")
    else:
        active = data.get("data", {}).get("activeTargets", [])
        if not active:
            _fail(failures, "Prometheus reports zero active targets")
        down = [
            f"{t.get('labels', {}).get('job', '?')}/{t.get('labels', {}).get('instance', '?')}"
            for t in active
            if t.get("health") != "up"
        ]
        for d in down:
            _fail(failures, f"target down: {d}")
        click.echo(f"  {len(active) - len(down)}/{len(active)} targets up")

    click.echo("=== Prometheus rules ===")
    ok, data, raw = proxy_get(PROM_SVC, PROM_PORT, "api/v1/rules", kc=kc, timeout=30)
    if not ok or not data:
        _fail(failures, "could not query Prometheus rules")
    else:
        groups = {g.get("name") for g in data.get("data", {}).get("groups", [])}
        for expected in ("sddc-node", "sddc-redfish", "sddc-linstor-drbd", "sddc-blackbox-slo", "sddc-k8s-control"):
            if expected not in groups:
                _fail(failures, f"PrometheusRule group missing: {expected}")
        click.echo(f"  {len(groups)} rule groups loaded")

    if cl is None:
        click.echo("=== Grafana (lab-current) ===")
        ok, data, raw = proxy_get(GRAFANA_SVC, GRAFANA_PORT, "api/health", kc=kc, timeout=20)
        if not ok or not data or data.get("database") != "ok":
            _fail(failures, f"Grafana /api/health not ok ({(raw or '')[:160]})")
        else:
            click.echo("  Grafana database ok")
        ok, _, _ = kubectl_cmd(["-n", MON_NS, "get", "secret", "sddc-grafana-datasources"], timeout=15, kubeconfig=kc)
        if not ok:
            _fail(failures, "sddc-grafana-datasources secret missing (run reconcile-global-grafana)")
        else:
            click.echo("  datasources secret present")

    if fault_test:
        _fault_test(kc, failures)

    if failures:
        raise SddcError(f"verify FAILED with {len(failures)} issue(s) - see evidence above.")
    click.echo("\nverify PASSED - all gates green.")


def _fault_test(kc, failures: list[str]) -> None:
    """P6: scale blackbox-exporter to 0, assert an alert fires, restore.

    Deterministic + reversible (blackbox is a Deployment). Asserts the
    alerting path end-to-end via Alertmanager /api/v2/alerts.
    """
    click.echo("=== Forced-fault test (blackbox-exporter → 0) ===")
    kubectl_cmd(
        ["-n", MON_NS, "scale", "deploy/blackbox-exporter", "--replicas=0"],
        timeout=30,
        kubeconfig=kc,
    )
    try:
        fired = False
        deadline = time.time() + 360
        while time.time() < deadline:
            ok, data, _ = proxy_get(ALERTMANAGER_SVC, ALERTMANAGER_PORT, "api/v2/alerts", kc=kc, timeout=20)
            if ok and isinstance(data, list):
                names = {
                    a.get("labels", {}).get("alertname") for a in data if a.get("status", {}).get("state") == "active"
                }
                if {"ProbeFailing", "BlackboxExporterDown"} & names or any(
                    n and n.endswith(("Down", "Failing")) for n in names
                ):
                    fired = True
                    break
            time.sleep(15)
        if fired:
            click.echo("  expected alert is firing - alerting path verified")
        else:
            _fail(failures, "no *Down/*Failing alert fired within 6m of the forced fault")
    finally:
        kubectl_cmd(
            ["-n", MON_NS, "scale", "deploy/blackbox-exporter", "--replicas=1"],
            timeout=30,
            kubeconfig=kc,
        )
        click.echo("  blackbox-exporter restored to 1 replica")
