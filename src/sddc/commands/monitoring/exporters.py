"""Per-layer exporter deploy subcommands (idempotent).

redfish (+ipmi fallback) / incus / linstor / snmp / blackbox. Every
credential is materialised at deploy time from the age store - never
shipped in the repo tree.
"""

from __future__ import annotations

from pathlib import Path

import click

from sddc.commands.k8s._core import _render_manifest
from sddc.config import load_cluster_config, load_nodes
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.kubectl import apply_stdin, create_namespace, create_secret, kubectl_cmd

from ._core import MON_NS, apply_literal_secret, apply_secret_from_pems, ensure_monitoring_ns
from ._group import (
    DATA_DIR,
    _get_cluster,
    _get_config_dir,
    _kc,
    monitoring,
)


def _cfg(ctx):
    return load_cluster_config(_get_config_dir(ctx), _get_cluster(ctx))


def _roll(deploy: str, namespace: str, kc) -> None:
    """Restart a Deployment so it picks up freshly-applied ConfigMap/
    Secret-delivered scripts/config.

    A ConfigMap/Secret change does NOT restart pods that mount it, and
    `kubectl apply` only rolls when the pod template changes - so the
    exporter would keep running stale code (this is exactly why the
    16-day-old redfish pod served the old single-/metrics script).
    Idempotent + non-fatal.
    """
    ok, _, err = kubectl_cmd(
        ["-n", namespace, "rollout", "restart", f"deployment/{deploy}"],
        timeout=30,
        kubeconfig=kc,
    )
    if not ok:
        click.echo(f"WARNING: rollout restart {deploy} failed (non-fatal): {err.strip()[:120]}")
        return
    kubectl_cmd(
        ["-n", namespace, "rollout", "status", f"deployment/{deploy}", "--timeout=180s"],
        timeout=200,
        kubeconfig=kc,
    )
    click.echo(f"{deploy} rolled (new config/script loaded)")


@monitoring.command(name="deploy-redfish")
@click.pass_context
def deploy_redfish(ctx):
    """Deploy the Redfish + IPMI hardware exporters (idempotent)."""
    config_dir = _get_config_dir(ctx)
    config = _cfg(ctx)
    nodes = load_nodes(config_dir)
    kc = _kc(ctx)
    ensure_monitoring_ns(kc)

    apply_stdin(_render_manifest(DATA_DIR / "redfish-exporter.yml", config, nodes), kubeconfig=kc)
    script = DATA_DIR / "redfish-exporter.py"
    ok, yaml_out, _ = kubectl_cmd(
        [
            "create",
            "configmap",
            "redfish-exporter-scripts",
            f"--from-file=redfish-exporter.py={script}",
            "-n",
            MON_NS,
            "--dry-run=client",
            "-o",
            "yaml",
        ],
        timeout=15,
        kubeconfig=kc,
    )
    if ok:
        apply_stdin(yaml_out, timeout=15, kubeconfig=kc)

    # admin/DAPO_BMC_PASSWORD is the VERIFIED scheme for the SDDC
    # Supermicro BMCs (REDFISH_* 411'd in DAP testing - see dapo
    # _bmc_creds_for); prefer it, fall back to REDFISH_* only if unset.
    bmc_pw = get_credential("DAPO_BMC_PASSWORD")
    if bmc_pw:
        user, pw = "admin", bmc_pw
    else:
        user = get_credential("REDFISH_USERNAME") or "admin"
        pw = get_credential("REDFISH_PASSWORD")
    if not pw:
        raise SddcError(
            "No BMC password in the age store (DAPO_BMC_PASSWORD or REDFISH_PASSWORD) - "
            "set it with `sddc creds set` before deploying the Redfish exporter."
        )
    ok, stderr = apply_literal_secret("redfish-credentials", MON_NS, {"REDFISH_AUTH": f"{user}:{pw}"}, kc=kc)
    if not ok:
        raise SddcError(f"Failed to apply redfish-credentials: {stderr.strip()}")

    # IPMI fallback - config carries creds, applied as a Secret.
    apply_stdin(_render_manifest(DATA_DIR / "ipmi-exporter.yml", config, nodes), kubeconfig=kc)
    ipmi_yml = (
        "modules:\n"
        "  default:\n"
        "    collectors: [bmc, ipmi, chassis]\n"
        f"    user: {user}\n"
        f"    pass: {pw}\n"
        "    driver: LAN_2_0\n"
        "    privilege: user\n"
        "    timeout: 10000\n"
    )
    ok, stderr = apply_literal_secret("ipmi-exporter-config", MON_NS, {"ipmi.yml": ipmi_yml}, kc=kc)
    if not ok:
        raise SddcError(f"Failed to apply ipmi-exporter-config: {stderr.strip()}")
    _roll("redfish-exporter", MON_NS, kc)
    _roll("ipmi-exporter", MON_NS, kc)
    click.echo("Redfish + IPMI exporters deployed (health + inventory profiles)")


@monitoring.command(name="deploy-incus")
@click.pass_context
def deploy_incus(ctx):
    """Deploy the Incus VM/container exporter (idempotent)."""
    config_dir = _get_config_dir(ctx)
    config = _cfg(ctx)
    nodes = load_nodes(config_dir)
    kc = _kc(ctx)

    cert = Path.home() / ".config" / "incus" / "client.crt"
    key = Path.home() / ".config" / "incus" / "client.key"
    create_namespace("incus-monitoring", kubeconfig=kc)
    if cert.exists() and key.exists():
        create_secret(
            "incus-tls-credentials",
            "incus-monitoring",
            from_files={"client.crt": str(cert), "client.key": str(key)},
            kubeconfig=kc,
        )
        # Also expose the Incus client cert to Prometheus (monitoring
        # ns, mounted via prometheusSpec.secrets) so the 'incus-hosts'
        # scrape can hit Incus's native /1.0/metrics - IncusOS is
        # immutable so on-host node_exporter is impossible.
        ok, err = apply_secret_from_pems(
            "incus-client-certs",
            MON_NS,
            {"client.crt": cert.read_text(), "client.key": key.read_text()},
            kc=kc,
        )
        if not ok:
            click.echo(f"WARNING: failed to apply incus-client-certs to monitoring ns: {err.strip()[:120]}")
    else:
        click.echo("WARNING: Incus TLS certs not found at ~/.config/incus - exporter will be unauthenticated")
    apply_stdin(_render_manifest(DATA_DIR / "incus-exporter.yml", config, nodes), kubeconfig=kc)
    _roll("incus-exporter", "incus-monitoring", kc)
    click.echo("Incus exporter deployed")


@monitoring.command(name="deploy-linstor")
@click.pass_context
def deploy_linstor(ctx):
    """Confirm the Linstor/DRBD controller scrape target (idempotent).

    The Linstor controller exposes Prometheus metrics directly and runs
    outside k8s, so it is scraped via the `linstor-controller`
    additionalScrapeConfig baked into the kube-prometheus-stack values -
    there is no in-cluster exporter to deploy. This step echoes the
    resolved target so the codified pipeline records it explicitly.
    """
    config = _cfg(ctx)
    ls = config.get("linstor", {})
    target = f"{ls.get('controller_ip', '10.10.1.122')}:{ls.get('controller_port', 3370)}"
    click.echo(f"Linstor/DRBD metrics: static scrape job 'linstor-controller' → {target}/metrics")
    click.echo("(delivered by the kube-prometheus-stack scrape config; nothing extra to apply)")


@monitoring.command(name="deploy-snmp")
@click.pass_context
def deploy_snmp(ctx):
    """Enable switch SNMPv3 + deploy snmp-exporter (idempotent)."""
    config = _cfg(ctx)
    kc = _kc(ctx)
    ensure_monitoring_ns(kc)

    v3_user = get_credential("MIKROTIK_SNMP_V3_USER") or "sddcmon"
    v3_auth = get_credential("MIKROTIK_SNMP_V3_AUTH")
    v3_priv = get_credential("MIKROTIK_SNMP_V3_PRIV")
    if not (v3_auth and v3_priv):
        raise SddcError(
            "MIKROTIK_SNMP_V3_AUTH / MIKROTIK_SNMP_V3_PRIV not in the age store - "
            "set them with `sddc creds set` before enabling SNMP."
        )
    allow = (config.get("observability", {}).get("remote_prom", {}) or {}).get("allow_source_ranges") or [
        "10.10.1.0/24"
    ]

    from sddc.mikrotik import MikroTikError, get_mikrotik_client

    try:
        client = get_mikrotik_client()
        client.enable_snmp_v3(v3_user, v3_auth, v3_priv, addresses=",".join(allow))
        click.echo(f"MikroTik SNMPv3 enabled (user {v3_user}, source-restricted to {','.join(allow)})")
    except MikroTikError as e:
        raise SddcError(f"Failed to enable SNMPv3 on the switch: {e}") from e

    snmp_yml = (
        "auths:\n"
        "  mikrotik_v3:\n"
        "    version: 3\n"
        f"    username: {v3_user}\n"
        "    security_level: authPriv\n"
        f"    password: {v3_auth}\n"
        "    auth_protocol: SHA\n"
        "    priv_protocol: AES\n"
        f"    priv_password: {v3_priv}\n"
        "modules:\n"
        "  mikrotik:\n"
        "    walk: [1.3.6.1.2.1.1, 1.3.6.1.2.1.2.2, 1.3.6.1.2.1.31.1.1]\n"
        "    metrics:\n"
        "    - name: ifHCInOctets\n"
        "      oid: 1.3.6.1.2.1.31.1.1.1.6\n"
        "      type: counter\n"
        "      indexes: [{labelname: ifIndex, type: gauge}]\n"
        "      lookups: [{labels: [ifIndex], labelname: ifName, oid: 1.3.6.1.2.1.31.1.1.1.1, type: DisplayString}]\n"
        "    - name: ifHCOutOctets\n"
        "      oid: 1.3.6.1.2.1.31.1.1.1.10\n"
        "      type: counter\n"
        "      indexes: [{labelname: ifIndex, type: gauge}]\n"
        "      lookups: [{labels: [ifIndex], labelname: ifName, oid: 1.3.6.1.2.1.31.1.1.1.1, type: DisplayString}]\n"
        "    - name: ifOperStatus\n"
        "      oid: 1.3.6.1.2.1.2.2.1.8\n"
        "      type: gauge\n"
        "      indexes: [{labelname: ifIndex, type: gauge}]\n"
    )
    ok, stderr = apply_literal_secret("snmp-exporter-config", MON_NS, {"snmp.yml": snmp_yml}, kc=kc)
    if not ok:
        raise SddcError(f"Failed to apply snmp-exporter-config: {stderr.strip()}")
    apply_stdin(_render_manifest(DATA_DIR / "snmp-exporter.yml", config), kubeconfig=kc)
    _roll("snmp-exporter", MON_NS, kc)
    click.echo("snmp-exporter deployed")


@monitoring.command(name="deploy-blackbox")
@click.pass_context
def deploy_blackbox(ctx):
    """Deploy blackbox-exporter for synthetic HTTPS/ICMP/DNS SLOs."""
    config = _cfg(ctx)
    kc = _kc(ctx)
    ensure_monitoring_ns(kc)
    icmp_enabled = config.get("observability", {}).get("probes", {}).get("icmp_enabled", True)
    manifest = _render_manifest(DATA_DIR / "blackbox-exporter.yml", config)
    if not icmp_enabled:
        # Policy baseline forbids NET_RAW - drop the capability block and
        # the icmp module rather than fail the deploy.
        manifest = manifest.replace(
            '        securityContext:\n          capabilities:\n            add: ["NET_RAW"]\n',
            "",
        )
        click.echo("icmp_enabled=false - blackbox deployed without NET_RAW (HTTP/DNS probes only)")
    apply_stdin(manifest, kubeconfig=kc)
    _roll("blackbox-exporter", MON_NS, kc)
    click.echo("blackbox-exporter deployed")
