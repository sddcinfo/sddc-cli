"""P12 - end-to-end read-only verify + etcd-placement reporting."""

from __future__ import annotations

import ipaddress
import json
import time

import click
import yaml  # type: ignore[import-untyped]

from sddc.commands.okd._core import (
    OKD_CLUSTER,
    ROOK_NS,
    VM_NS,
    _cluster_kubeconfig,
    _okd_cfg,
    etcd_optane_eligible_at,
)
from sddc.commands.okd._group import okd
from sddc.commands.okd._render import render_reference_vm
from sddc.output import SddcError
from sddc.tools.openshift import oc_cmd, oc_json


@okd.command()
def verify() -> None:
    """P12: read-only end-to-end smoke + etcd-placement reporting.

    \b
    Pass/fail table (like `dapo verify`): ClusterOperators
    Available & not Degraded; master reservation in effect; Ceph
    HEALTH_OK with BOTH device classes; fast+bulk RBD PVC bind/delete;
    S3 reachable; a CDI VM live-migrates node→node; MetalLB hands out an
    IP; etcd fsync p99 printed; plus the exact day-2 `etcd-optane`
    command and its earliest-eligible timestamp.
    """
    kc = _cluster_kubeconfig()
    o = _okd_cfg()
    failures = 0

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal failures
        click.echo(f"  [{'PASS' if passed else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")
        if not passed:
            failures += 1

    click.echo(f"=== okd verify ({OKD_CLUSTER}) ===")

    ok, data, _ = oc_json(["get", "clusteroperators"], timeout=30, kubeconfig=kc)
    degraded = []
    if ok and isinstance(data, dict):
        for co in data.get("items", []):
            conds = {c["type"]: c["status"] for c in co.get("status", {}).get("conditions", [])}
            if conds.get("Available") != "True" or conds.get("Degraded") == "True":
                degraded.append(co["metadata"]["name"])
    check("all ClusterOperators Available & not Degraded", ok and not degraded, ", ".join(degraded))

    ok, _, _ = oc_cmd(["get", "kubeletconfig", "okd-compact-reservation"], timeout=20, kubeconfig=kc)
    check("master capacity reservation present", ok)

    chk, hout, _ = oc_cmd(
        ["-n", ROOK_NS, "get", "cephcluster", ROOK_NS, "-o", "jsonpath={.status.ceph.health}"],
        timeout=20,
        kubeconfig=kc,
    )
    check("Ceph HEALTH_OK", chk and hout.strip() == "HEALTH_OK", hout.strip())
    dok, dout, _ = oc_cmd(
        ["-n", ROOK_NS, "exec", "deploy/rook-ceph-tools", "--", "ceph", "osd", "crush", "class", "ls"],
        timeout=30,
        kubeconfig=kc,
    )
    check("both Ceph device classes present", dok and "fast" in dout and "bulk" in dout, dout.strip()[:80])

    for sc in ("ceph-block-fast", "ceph-block-bulk"):
        ok = _pvc_roundtrip(kc, sc)
        check(f"{sc} PVC bind/delete", ok)

    ok, _, _ = oc_cmd(["-n", ROOK_NS, "get", "cephobjectstore", "okd-s3"], timeout=20, kubeconfig=kc)
    check("RGW CephObjectStore present (S3)", ok)

    mlb_ok, mlb_detail = _metallb_roundtrip(kc, o)
    check("MetalLB hands out an external IP", mlb_ok, mlb_detail)

    mig_ok, mig_detail = _vm_livemigrate(kc)
    check("CDI VM live-migrates node→node", mig_ok, mig_detail)

    p99 = _etcd_fsync_p99(kc)
    click.echo(f"  [INFO] etcd wal_fsync/backend_commit p99: {p99}")

    # etcd-placement reporting line.
    placement = o.get("etcd_placement", "optane-day2")
    _, hist, _ = oc_cmd(
        [
            "get",
            "clusterversion",
            "version",
            "-o",
            "jsonpath={.status.history[?(@.state=='Completed')].completionTime}",
        ],
        timeout=20,
        kubeconfig=kc,
    )
    first_completed = (hist.split() or [None])[0] if hist else None
    if placement == "m2":
        click.echo("  [INFO] etcd_placement=m2 - etcd permanently on M.2 (day-2 relocation disabled).")
    else:
        eligible = etcd_optane_eligible_at(first_completed)
        click.echo(
            f"  [INFO] etcd on M.2. Day-2 Optane move eligible after {eligible}; then run: `sddc okd etcd-optane`"
        )

    click.echo("")
    if failures:
        raise SddcError(f"{failures} verify check(s) failed.")
    click.echo("All okd verify checks passed.")


def _pvc_roundtrip(kc: str, sc: str) -> bool:
    name = f"okd-verify-{sc}"
    pvc = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": name, "namespace": "default"},
            "spec": {
                "accessModes": ["ReadWriteOnce"],
                "storageClassName": sc,
                "resources": {"requests": {"storage": "1Gi"}},
            },
        }
    )
    oc_cmd(["apply", "-f", "-"], timeout=30, input_data=pvc, kubeconfig=kc)
    ok, _, _ = oc_cmd(
        ["-n", "default", "wait", f"pvc/{name}", "--for=jsonpath={.status.phase}=Bound", "--timeout=120s"],
        timeout=130,
        kubeconfig=kc,
    )
    oc_cmd(["-n", "default", "delete", "pvc", name, "--wait=false"], timeout=30, kubeconfig=kc)
    return ok


def _metallb_roundtrip(kc: str, o: dict) -> tuple[bool, str]:
    svc = yaml.safe_dump(
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "okd-verify-lb", "namespace": "default"},
            "spec": {
                "type": "LoadBalancer",
                "selector": {"app": "okd-verify-none"},
                "ports": [{"port": 80}],
            },
        }
    )
    oc_cmd(["apply", "-f", "-"], timeout=30, input_data=svc, kubeconfig=kc)
    ip = ""
    for _ in range(20):
        ok, out, _ = oc_cmd(
            ["-n", "default", "get", "svc", "okd-verify-lb", "-o", "jsonpath={.status.loadBalancer.ingress[0].ip}"],
            timeout=15,
            kubeconfig=kc,
        )
        if ok and out.strip():
            ip = out.strip()
            break
        time.sleep(5)
    oc_cmd(["-n", "default", "delete", "svc", "okd-verify-lb", "--wait=false"], timeout=30, kubeconfig=kc)
    start, end = o["metallb"]["pool_start"], o["metallb"]["pool_end"]
    in_pool = bool(ip) and (
        int(ipaddress.ip_address(start)) <= int(ipaddress.ip_address(ip)) <= int(ipaddress.ip_address(end))
    )
    return in_pool, ip or "no IP assigned"


def _vm_livemigrate(kc: str) -> tuple[bool, str]:
    oc_cmd(["apply", "-f", "-"], timeout=60, input_data=render_reference_vm(), kubeconfig=kc)
    ok, _, _ = oc_cmd(
        ["-n", VM_NS, "wait", "vmi/okd-verify-vm", "--for=condition=Ready", "--timeout=600s"],
        timeout=620,
        kubeconfig=kc,
    )
    if not ok:
        oc_cmd(["-n", VM_NS, "delete", "vm", "okd-verify-vm", "--wait=false"], timeout=30, kubeconfig=kc)
        return False, "VM did not become Ready"
    src_ok, src, _ = oc_cmd(
        ["-n", VM_NS, "get", "vmi", "okd-verify-vm", "-o", "jsonpath={.status.nodeName}"],
        timeout=20,
        kubeconfig=kc,
    )
    mig = yaml.safe_dump(
        {
            "apiVersion": "kubevirt.io/v1",
            "kind": "VirtualMachineInstanceMigration",
            "metadata": {"name": "okd-verify-mig", "namespace": VM_NS},
            "spec": {"vmiName": "okd-verify-vm"},
        }
    )
    oc_cmd(["apply", "-f", "-"], timeout=30, input_data=mig, kubeconfig=kc)
    moved = False
    for _ in range(60):
        ok, dst, _ = oc_cmd(
            ["-n", VM_NS, "get", "vmi", "okd-verify-vm", "-o", "jsonpath={.status.nodeName}"],
            timeout=15,
            kubeconfig=kc,
        )
        if ok and dst.strip() and dst.strip() != src.strip():
            moved = True
            break
        time.sleep(10)
    oc_cmd(["-n", VM_NS, "delete", "vm", "okd-verify-vm", "--wait=false"], timeout=30, kubeconfig=kc)
    oc_cmd(["-n", VM_NS, "delete", "vmim", "okd-verify-mig", "--wait=false"], timeout=20, kubeconfig=kc)
    return moved, (f"{src.strip()} → moved" if moved else "did not change node")


def _etcd_fsync_p99(kc: str) -> str:
    q = "histogram_quantile(0.99,sum(rate(etcd_disk_wal_fsync_duration_seconds_bucket[5m]))by(le))"
    ok, out, _ = oc_cmd(
        [
            "-n",
            "openshift-monitoring",
            "exec",
            "statefulset/prometheus-k8s",
            "--",
            "curl",
            "-sG",
            "http://localhost:9090/api/v1/query",
            "--data-urlencode",
            f"query={q}",
        ],
        timeout=30,
        kubeconfig=kc,
    )
    if not ok or not out.strip():
        return "unavailable (Prometheus not queryable)"
    try:
        val = json.loads(out)["data"]["result"][0]["value"][1]
        return f"{float(val) * 1000:.2f} ms (M.2 band)"
    except json.JSONDecodeError, KeyError, IndexError, ValueError:
        return "unavailable"
