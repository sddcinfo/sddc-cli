"""deploy - the idempotent full-stack observability orchestrator.

Delegates to the self-idempotent subcommands via the shared _run_step
primitive (same pattern as `sddc dapo cluster-up`), in a fixed order:
rules run LAST (after every exporter exists) and the central Grafana
datasources are reconciled at the very end regardless of target cluster.
"""

from __future__ import annotations

import click

from sddc.tools.steps import _run_step

from ._group import _get_cluster, monitoring


@monitoring.command(name="deploy")
@click.option("--skip-node-exporters", is_flag=True, help="Skip the bare-metal Ansible step.")
@click.pass_context
def deploy(ctx, skip_node_exporters):
    """Deploy/observe the entire stack for the target cluster (idempotent).

    Safe to re-run after a partial failure - every step re-converges.
    """
    cluster = _get_cluster(ctx)
    g = ["monitoring"] + (["--cluster", cluster] if cluster else [])

    _run_step("mtls-pki (cross-cluster trust)", ["monitoring", "mtls-pki"], timeout=120)
    # etcd-pki BEFORE deploy-stack: the stack mounts the
    # kube-etcd-client-certs secret into Prometheus
    # (prometheusSpec.secrets), so it MUST exist first or the Prometheus
    # pod is stuck Pending on a missing-secret volume. etcd-pki
    # self-ensures the monitoring namespace, so it is safe to run first.
    _run_step("etcd-pki", [*g, "etcd-pki"], timeout=180)
    _run_step("deploy-stack", [*g, "deploy-stack"], timeout=900)
    _run_step("wait-stack-ready", [*g, "wait-stack-ready"], timeout=900)
    if not skip_node_exporters:
        _run_step("install-node-exporters", [*g, "install-node-exporters"], timeout=1200)
    _run_step("deploy-redfish", [*g, "deploy-redfish"], timeout=300)
    _run_step("deploy-incus", [*g, "deploy-incus"], timeout=300)
    _run_step("deploy-linstor", [*g, "deploy-linstor"], timeout=120)
    _run_step("deploy-snmp", [*g, "deploy-snmp"], timeout=300)
    _run_step("deploy-blackbox", [*g, "deploy-blackbox"], timeout=300)
    _run_step("deploy-exporters-builtin", [*g, "deploy-exporters-builtin"], timeout=300)
    _run_step("dashboards", [*g, "dashboards"], timeout=120)
    # Rules LAST - every exporter target now exists, so a real receiver
    # sees no bootstrap TargetDown noise (deploy-rules also installs a
    # deploy-window silence).
    _run_step("deploy-rules", [*g, "deploy-rules"], timeout=180)
    # Central Grafana lives on lab-current - reconcile its per-cluster
    # datasources at the end no matter which cluster we just deployed.
    _run_step(
        "reconcile-global-grafana (lab-current)",
        ["monitoring", "reconcile-global-grafana"],
        timeout=180,
    )

    click.echo(
        f"\nmonitoring deploy complete for '{cluster or '(default/lab-current)'}'. "
        f"Verify with: sddc monitoring{' --cluster ' + cluster if cluster else ''} verify"
    )
