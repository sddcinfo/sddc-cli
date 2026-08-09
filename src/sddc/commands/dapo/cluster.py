"""sddc dapo - Phase 2 cluster-up + Phase 3 prereqs commands.

Split out of the original single-file ``sddc.commands.dapo`` module.
Behaviour, docstrings and comments are unchanged.
"""

from __future__ import annotations

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError

from ._core import (
    DEFAULT_DAP_CLUSTER,
    _ensure_dnsmasq_external_listen,
    _run_step,
    _write_dnsmasq_records,
)
from ._group import dapo


@dapo.command(name="cluster-up")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--skip-preflight", is_flag=True, help="Skip the preflight gate (not recommended).")
def cluster_up(cluster: str, skip_preflight: bool) -> None:
    """Build the parallel Talos cluster end-to-end (idempotent).

    \b
    Codified Phase 2 - every step delegates to an idempotent
    `sddc talos`/`sddc k8s` subcommand scoped to --cluster, so the whole
    build is safe to re-run after a partial failure. NEVER touches the
    default/live cluster. Hard gate: `generate-configs --validate-only`
    must pass (pinned Talos/k8s pair) before any VM is created.
    """
    if cluster == "lab-current":
        raise SddcError("Refusing to run cluster-up against 'lab-current' (the live cluster).")

    if not skip_preflight:
        _run_step("Preflight", ["dapo", "preflight", "--cluster", cluster], timeout=120)

    t = ["talos", "--cluster", cluster]
    k = ["k8s", "--cluster", cluster]

    _run_step("Talos: download image", [*t, "download-image"], timeout=1200)
    _run_step("Talos: import image into Incus", [*t, "import-image"], timeout=900)
    # HARD gate - pinned Talos/k8s pair must validate before any VM.
    _run_step("Talos: generate + validate configs", [*t, "generate-configs", "--validate-only"], timeout=300)
    # Generous timeouts: these are long real operations (8 VMs × per-VM
    # Talos-API wait + reboots; etcd bring-up; CSI rollout). cluster-up
    # is idempotent so a re-run resumes cheaply.
    _run_step("Talos: create VMs", [*t, "create-vms"], timeout=1800)
    _run_step("Talos: apply machine configs", [*t, "apply-configs"], timeout=2700)
    _run_step("Talos: bootstrap Kubernetes", [*t, "bootstrap"], timeout=2400)
    _run_step("k8s: deploy Cilium CNI", [*k, "deploy-cni"], timeout=900)
    _run_step("k8s: deploy Piraeus storage", [*k, "deploy-piraeus"], timeout=1200)
    _run_step("k8s: deploy MetalLB", [*k, "deploy-metallb"], timeout=600)
    _run_step("k8s: deploy NGINX ingress", [*k, "deploy-ingress"], timeout=600)

    click.echo(f"\ncluster-up complete for '{cluster}'. Verify with: sddc talos --cluster {cluster} verify")


@dapo.command()
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
def prereqs(cluster: str) -> None:
    """Phase 3: cert-manager + Istio + in-cluster registry + DNS (idempotent).

    \b
    Delegates to the idempotent, cluster-scoped `sddc k8s` deploy
    commands, then publishes the DAP hostnames into mgmt's dnsmasq.
    The Phase-3c registry canary runs from the dap-runner (see
    `sddc dapo runner up`) and is gated inside `sddc dapo install`.
    """
    if cluster == "lab-current":
        raise SddcError("Refusing to run prereqs against 'lab-current' (the live cluster).")

    config = load_cluster_config(cluster=cluster)
    mlb = config.get("metallb", {})
    domain = config.get("cluster", {}).get("domain", "sddc.info")

    k = ["k8s", "--cluster", cluster]
    _run_step("k8s: deploy cert-manager + CA issuer", [*k, "deploy-cert-manager"], timeout=600)
    _run_step("k8s: deploy Istio", [*k, "deploy-istio"], timeout=900)
    _run_step("k8s: deploy bootstrap registry", [*k, "deploy-registry"], timeout=600)
    # FQDN-mode portal-nginx:443 requires PROXY protocol (chart
    # ip_mode=false); ingress-nginx cannot send it → 502 on the IAM
    # token fetch. Deploy the MetalLB-fronted HAProxy send-proxy-v2
    # front so dap-portal.sddc.info gets exactly DAP's proxy-protocol
    # contract.
    _run_step("k8s: deploy portal proxy-protocol front", [*k, "deploy-portal-proxy"], timeout=300)

    records = {}
    if mlb.get("registry_ip"):
        records[f"registry.{domain}"] = mlb["registry_ip"]
    if mlb.get("istio_ingress_ip"):
        # DAP API/portal-orchestrator goes through the Istio gateway.
        records[f"dap-orchestrator.{domain}"] = mlb["istio_ingress_ip"]
        records[f"mtls-dap-orchestrator.{domain}"] = mlb["istio_ingress_ip"]
        records[f"mtls-recovery-dap-orchestrator.{domain}"] = mlb["istio_ingress_ip"]
    # Portal resolves to the HAProxy PROXY-protocol front's MetalLB IP
    # (metallb.portal_ip), NOT ingress-nginx - see deploy-portal-proxy.
    if mlb.get("portal_ip"):
        records[f"dap-portal.{domain}"] = mlb["portal_ip"]

    click.echo(f"\n=== DNS (dnsmasq on mgmt): {len(records)} record(s) ===")
    for h, ip in sorted(records.items()):
        click.echo(f"    {h} → {ip}")
    if _write_dnsmasq_records(records):
        click.echo("  dnsmasq updated + reloaded")
    else:
        click.echo("  WARNING: dnsmasq update did not complete - add the records above manually")

    # Optionally also serve those records on an office-LAN IP so an
    # upstream resolver (e.g. a UniFi gateway conditional-forwarding
    # *.sddc.info) can reach them without a tunnel/hosts file.
    ext = config.get("dnsmasq_external_listen") or {}
    if ext.get("address") and ext.get("interface"):
        if _ensure_dnsmasq_external_listen(ext["address"], ext["interface"]):
            click.echo(f"  dnsmasq external listen applied ({ext['address']} via {ext['interface']})")
        else:
            click.echo(f"  dnsmasq external listen already current ({ext['address']})")

    click.echo(
        f"\nprereqs complete for '{cluster}'. Next: `sddc dapo runner up` then "
        "`sddc dapo install` (which runs the Phase-3c canary gate first)."
    )


@dapo.command(name="expose-dns")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--address", default=None, help="Listen IP (default: cluster-config dnsmasq_external_listen.address).")
@click.option("--interface", default=None, help="NIC (default: cluster-config dnsmasq_external_listen.interface).")
def expose_dns(cluster: str, address: str | None, interface: str | None) -> None:
    """Make mgmt's dnsmasq answer *.sddc.info on the office-LAN IP (idempotent).

    \b
    The lab dnsmasq binds only to 10.10.1.1/br-prov, so a UniFi/office
    resolver forwarding *.sddc.info to mgmt's office IP gets nothing.
    Adds a managed listen-address drop-in (DNS only, no DHCP on that
    NIC) and restarts dnsmasq iff the config changed. Safe to re-run;
    `prereqs` calls this automatically when cluster-config sets
    dnsmasq_external_listen.
    """
    config = load_cluster_config(cluster=cluster)
    ext = config.get("dnsmasq_external_listen") or {}
    addr = address or ext.get("address")
    nic = interface or ext.get("interface")
    if not addr or not nic:
        raise SddcError(
            "No external listen configured - set cluster-config "
            "dnsmasq_external_listen.{address,interface} or pass --address/--interface."
        )
    changed = _ensure_dnsmasq_external_listen(addr, nic)
    click.echo(f"expose-dns: {addr} via {nic} - {'applied (dnsmasq restarted)' if changed else 'already current'}.")
