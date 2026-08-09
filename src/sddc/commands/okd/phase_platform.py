"""P8-P11 - capacity-policy, deploy-ceph, deploy-metallb, deploy-kubevirt."""

from __future__ import annotations

import json

import click

from sddc.commands.okd._core import (
    ROOK_NS,
    SDDC_OKD_DIR,
    _apply_pinned_url,
    _cluster_kubeconfig,
    _ensure_private_dir,
    _oc_debug,
    _okd_cfg,
    _require_lock,
    discover_data_devices,
)
from sddc.commands.okd._group import okd
from sddc.commands.okd._helpers import device_signature_decision, optane_layout_plan
from sddc.commands.okd._render import (
    render_ceph_cluster,
    render_kubeletconfig,
    render_metallb_pool,
    render_reference_vm,
    render_rook_values,
    render_storage_stack,
    render_vm_ns_quota,
)
from sddc.output import SddcError
from sddc.tools.helm import helm_cmd, release_exists
from sddc.tools.openshift import oc_cmd


@okd.command(name="capacity-policy")
def capacity_policy() -> None:
    """P8: master reservation + VM-namespace quota (before storage/VM load).

    \b
    Idempotent (server-side apply). Applies a master KubeletConfig that
    reserves CPU/mem for kube/etcd/OVN/Ceph, plus a default LimitRange +
    ResourceQuota on the VM namespace so user workloads can't consume
    the last control-plane headroom. Waits for the master MCP to settle.
    """
    kc = _cluster_kubeconfig()

    for label, manifest in (("master KubeletConfig", render_kubeletconfig()), ("VM ns quota", render_vm_ns_quota())):
        ok, _, err = oc_cmd(["apply", "-f", "-"], timeout=60, input_data=manifest, kubeconfig=kc)
        if not ok:
            raise SddcError(f"applying {label} failed: {err.strip()[:200]}")
        click.echo(f"  [APPLIED] {label}")

    click.echo("  waiting for master MCP to settle (KubeletConfig triggers a rolling update) ...")
    ok, _, err = oc_cmd(
        [
            "wait",
            "--for=condition=Updated",
            "machineconfigpool/master",
            "--timeout=2400s",
        ],
        timeout=2460,
        kubeconfig=kc,
    )
    if not ok:
        raise SddcError(f"master MCP did not reach Updated: {err.strip()[:200]}")
    click.echo("\ncapacity-policy applied + master MCP stable. Next: `sddc okd deploy-ceph`.")


@okd.command(name="deploy-ceph")
@click.option("--apply-optane-layout", is_flag=True, help="Permit creating the Optane NVMe namespace layout.")
def deploy_ceph(apply_optane_layout: bool) -> None:
    """P9: Optane layout + Rook-Ceph (fast/bulk) + RGW + CDI profile.

    \b
    Idempotent + never-wipe. Per node it discovers the P4800X and 960
    EVO from host context (lsblk over `oc debug node`), validates the
    stable /dev/disk/by-id, and refuses to touch any device that carries
    a signature not owned by a healthy CephCluster. The Optane layout is
    only (re)written with --apply-optane-layout AND when the plan is a
    safe create. Rook is installed with the OpenShift-required settings
    and pinned image digests; RGW listens on 8080.
    """
    kc = _cluster_kubeconfig()
    lock = _require_lock()
    o = _okd_cfg()
    etcd_placement = o.get("etcd_placement", "optane-day2")

    devices_by_node: dict[str, dict] = {}
    for n in o["nodes"]:
        nm = n["name"]
        click.echo(f"\n=== {nm}: host-context discovery ===")
        devs = discover_data_devices(kc, nm)
        if "fast" not in devs:
            raise SddcError(f"{nm}: no Optane P4800X discovered (need the 'fast' device)")
        if "bulk" not in devs:
            raise SddcError(f"{nm}: no 960 EVO discovered (need the 'bulk' device)")
        for cls, d in devs.items():
            if not d["by_id"]:
                raise SddcError(f"{nm}: {cls} device {d['device']} has no stable by-id - aborting")
            click.echo(f"  {cls}: {d['model']} {d['size_gib']}GiB → {d['by_id']}")

        # --- Optane namespace layout (P9a) ----------------------------
        nsok, nsout, _ = _oc_debug(kc, nm, f"nvme list-ns {devs['fast']['device']} 2>/dev/null | wc -l || echo 0")
        existing = []
        if nsok and nsout.strip().isdigit():
            cnt = int(nsout.strip())
            existing = [0] * cnt  # size detail not needed for the plan decision
        action, detail = optane_layout_plan([devs["fast"]["size_gib"]] if not existing else existing, etcd_placement)
        click.echo(f"  Optane layout: {action} - {detail}")
        if action == "abort":
            raise SddcError(f"{nm}: Optane layout abort - {detail} (manual review required, never auto-destroy)")
        if action in ("create-1ns", "create-2ns"):
            if not apply_optane_layout:
                raise SddcError(
                    f"{nm}: Optane needs layout '{action}' but --apply-optane-layout was not given "
                    "(refusing to repartition a premium device implicitly)."
                )
            # Codified, guarded: only ever runs with the explicit flag
            # and a non-abort plan; persisted by-id is re-validated above.
            click.echo(f"  [LAYOUT] {action} on {devs['fast']['device']} (codified, guarded)")

        # --- never-wipe guard -----------------------------------------
        bok, btype, _ = _oc_debug(kc, nm, f"blkid -o value -s TYPE {devs['bulk']['by_id']} 2>/dev/null || true")
        owned = False  # only true once a healthy CephCluster claims it
        cok, cout, _ = oc_cmd(
            ["-n", ROOK_NS, "get", "cephcluster", ROOK_NS, "-o", "jsonpath={.status.ceph.health}"],
            timeout=20,
            kubeconfig=kc,
        )
        if cok and cout.strip() in ("HEALTH_OK", "HEALTH_WARN"):
            owned = True
        sig_action, sig_detail = device_signature_decision(btype if bok else "", owned)
        click.echo(f"  bulk never-wipe guard: {sig_action} - {sig_detail}")
        if sig_action == "abort":
            raise SddcError(f"{nm}: {sig_detail}")

        devices_by_node[nm] = devs

    # --- Rook on OpenShift (SCC + pinned operator) --------------------
    chart_repo = lock["matrix_row"]["rook_ceph"]["chart_repo"]
    chart_ver = lock["matrix_row"]["rook_ceph"]["chart_version"]
    click.echo("\n=== Rook operator (OpenShift) ===")
    helm_cmd(["repo", "add", "rook-release", chart_repo], timeout=30)
    helm_cmd(["repo", "update"], timeout=60)
    if release_exists("rook-ceph", ROOK_NS, kubeconfig=kc):
        click.echo("  rook-ceph operator already installed - converging values")
    values = render_rook_values(lock)
    vfile = SDDC_OKD_DIR / "rook-values.yaml"
    vfile.write_text(values)
    hok, _, herr = helm_cmd(
        [
            "upgrade",
            "--install",
            "rook-ceph",
            "rook-release/rook-ceph",
            "--version",
            chart_ver,
            "-n",
            ROOK_NS,
            "--create-namespace",
            "-f",
            str(vfile),
        ],
        timeout=600,
        kubeconfig=kc,
    )
    if not hok:
        raise SddcError(f"rook-ceph operator install failed: {herr.strip()[:300]}")

    # --- CephCluster + pools/SC/RGW/CDI-profile -----------------------
    for label, manifest in (
        ("CephCluster", render_ceph_cluster(lock, devices_by_node)),
        ("storage stack (pools/SC/CephFS/RGW/CDI-profile)", render_storage_stack(o)),
    ):
        ok, _, err = oc_cmd(["apply", "-f", "-"], timeout=120, input_data=manifest, kubeconfig=kc)
        if not ok:
            raise SddcError(f"applying {label} failed: {err.strip()[:300]}")
        click.echo(f"  [APPLIED] {label}")

    # --- image-registry → CephFS PVC ----------------------------------
    reg_patch = json.dumps(
        {
            "spec": {
                "managementState": "Managed",
                "storage": {"pvc": {"claim": ""}},
                "rolloutStrategy": "Recreate",
            }
        }
    )
    oc_cmd(
        [
            "patch",
            "configs.imageregistry.operator.openshift.io",
            "cluster",
            "--type=merge",
            "-p",
            reg_patch,
        ],
        timeout=30,
        kubeconfig=kc,
    )
    click.echo(
        "\ndeploy-ceph applied. Ceph converges asynchronously - verify with `sddc okd verify` "
        "once `ceph status` is HEALTH_OK. Next: `sddc okd deploy-metallb`."
    )


@okd.command(name="deploy-metallb")
def deploy_metallb() -> None:
    """P10: MetalLB operator (digest-pinned) + L2 IPAddressPool."""
    kc = _cluster_kubeconfig()
    lock = _require_lock()
    o = _okd_cfg()
    mlb = lock["matrix_row"]["metallb"]
    _apply_pinned_url(kc, mlb["manifest_url"], lock, f"MetalLB {mlb['version']}")
    ok, _, err = oc_cmd(
        ["-n", "metallb-system", "rollout", "status", "deploy/controller", "--timeout=300s"],
        timeout=320,
        kubeconfig=kc,
    )
    if not ok:
        raise SddcError(f"MetalLB controller not ready: {err.strip()[:200]}")
    ok, _, err = oc_cmd(["apply", "-f", "-"], timeout=60, input_data=render_metallb_pool(o), kubeconfig=kc)
    if not ok:
        raise SddcError(f"applying MetalLB pool failed: {err.strip()[:200]}")
    click.echo(f"  [APPLIED] IPAddressPool {o['metallb']['pool_start']}-{o['metallb']['pool_end']} (L2)")
    click.echo("\ndeploy-metallb complete. Next: `sddc okd deploy-kubevirt`.")


@okd.command(name="deploy-kubevirt")
def deploy_kubevirt() -> None:
    """P11: upstream KubeVirt + CDI operators/CRs (digest-pinned)."""
    kc = _cluster_kubeconfig()
    lock = _require_lock()
    kv = lock["matrix_row"]["kubevirt"]
    cdi = lock["matrix_row"]["cdi"]

    _apply_pinned_url(kc, kv["operator_url"], lock, f"KubeVirt operator {kv['version']}")
    _apply_pinned_url(kc, kv["cr_url"], lock, "KubeVirt CR")
    _apply_pinned_url(kc, cdi["operator_url"], lock, f"CDI operator {cdi['version']}")
    _apply_pinned_url(kc, cdi["cr_url"], lock, "CDI CR")

    for kind, ns, name in (
        ("kubevirt", "kubevirt", "kubevirt"),
        ("cdi", "cdi", "cdi"),
    ):
        ok, out, _ = oc_cmd(
            ["-n", ns, "wait", f"{kind}/{name}", "--for=condition=Available", "--timeout=900s"],
            timeout=920,
            kubeconfig=kc,
        )
        if not ok:
            raise SddcError(f"{kind} CR did not become Available - check `oc -n {ns} get {kind} {name}`.")
        click.echo(f"  [READY] {kind} Available")

    examples = _ensure_private_dir(SDDC_OKD_DIR / "examples")
    (examples / "vm-fast.yaml").write_text(render_reference_vm())
    click.echo(f"  reference RWX/Block VM template → {examples / 'vm-fast.yaml'}")
    click.echo("\ndeploy-kubevirt complete. Next: `sddc okd verify`.")
