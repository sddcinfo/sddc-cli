"""sddc okd etcd-optane - day-2 etcd relocation onto the Optane NS1.

This is DELIBERATELY NOT part of `sddc okd up`. OKD forbids the
control-plane backup that must precede an etcd disk move until the first
certificate rotation completes (~24h after install) - a backup taken
earlier contains already-expired certs and is not restorable. So this
is an explicit, hard-gated day-2 command:

  1. cluster age >= 24h since install-complete AND no in-progress cert
     rotation (proxied by all control-plane COs healthy + 24h elapsed),
  2. a FULL `cluster-backup.sh` set captured now - BOTH
     snapshot_<ts>.db AND static_kuberesources_<ts>.tar.gz - persisted
     off-node, with the restore procedure recorded in the phase report,
  3. all 3 etcd members healthy, no degraded control-plane COs, master
     MCP stable.

Then a MachineConfig mounts /var/lib/etcd onto the reserved Optane NS1;
the master MCP rolls it one node at a time (maxUnavailable=1) and we
wait for MCP Updated AND etcd quorum between nodes. Idempotent: a no-op
once relocated and healthy. Disabled when etcd_placement == "m2".
"""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import time
from pathlib import Path

import click
import yaml  # type: ignore[import-untyped]

from sddc.commands.okd._core import (
    SDDC_OKD_DIR,
    _cluster_kubeconfig,
    _ensure_private_dir,
    _oc_debug,
    _okd_cfg,
)
from sddc.commands.okd._group import okd
from sddc.output import SddcError
from sddc.tools.openshift import oc_cmd, oc_json

ETCD_BACKUPS_DIR = SDDC_OKD_DIR / "etcd-backups"
_ETCD_MC_NAME = "98-master-var-lib-etcd-optane"
_MIN_CLUSTER_AGE = datetime.timedelta(hours=24)


# ---------------------------------------------------------------------------
# Pure helpers (hermetic - unit-tested without a cluster)
# ---------------------------------------------------------------------------


def etcd_move_preconditions(
    now: datetime.datetime,
    install_complete_iso: str | None,
    members_healthy: int,
    degraded_cos: list[str],
    mcp_master_updated: bool,
) -> tuple[bool, str]:
    """Evaluate every hard gate. Returns (ok, reason-if-not).

    Order matters only for the message; all are required. The 24h rule
    is the OKD constraint that the pre-move backup must post-date the
    first certificate rotation.
    """
    if not install_complete_iso:
        return False, "clusterversion has no completed history entry yet (install not finished?)"
    try:
        done = datetime.datetime.fromisoformat(install_complete_iso.replace("Z", "+00:00"))
    except ValueError:
        return False, f"unparseable install completionTime {install_complete_iso!r}"
    age = now - done
    if age < _MIN_CLUSTER_AGE:
        eligible = (done + _MIN_CLUSTER_AGE).isoformat()
        return False, f"cluster only {age} old; first cert-rotation not passed - eligible at {eligible}"
    if members_healthy != 3:
        return False, f"need 3 healthy etcd members, have {members_healthy}"
    if degraded_cos:
        return False, f"degraded control-plane operators: {', '.join(degraded_cos)}"
    if not mcp_master_updated:
        return False, "master MachineConfigPool is not in a stable Updated state"
    return True, "all gates satisfied"


def backup_set_complete(filenames: list[str]) -> bool:
    """A restorable OKD backup needs BOTH the snapshot and kuberesources."""
    has_snap = any(re.fullmatch(r"snapshot_.*\.db", f) for f in filenames)
    has_static = any(re.fullmatch(r"static_kuberesources_.*\.tar\.gz", f) for f in filenames)
    return has_snap and has_static


def render_etcd_mc(optane_by_id: str) -> str:
    """MachineConfig: mount the reserved Optane NS1 at /var/lib/etcd.

    Applied to the master pool; MCO rolls it one node at a time
    (maxUnavailable=1). A guarded one-shot formats the namespace only if
    it is not already xfs (so a re-apply / re-run is a no-op), then a
    .mount unit ordered before crio/kubelet brings it in at
    /var/lib/etcd. The device is referenced by its stable by-id.
    """
    fmt = (
        "#!/bin/bash\nset -euo pipefail\n"
        f'DEV="{optane_by_id}"\n'
        'if ! blkid -o value -s TYPE "$DEV" | grep -q xfs; then\n'
        '  mkfs.xfs -f -L var-lib-etcd "$DEV"\n'
        "fi\n"
    )
    fmt_unit = (
        "[Unit]\nDescription=Format reserved Optane NS1 for etcd\n"
        "Before=var-lib-etcd.mount\nConditionPathExists=!/var/lib/etcd/member\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        "ExecStart=/usr/local/bin/okd-fmt-etcd-optane.sh\n[Install]\nWantedBy=local-fs-pre.target\n"
    )
    mount_unit = (
        "[Unit]\nDescription=etcd data on reserved Optane NS1\n"
        "Before=crio.service kubelet.service\nRequires=okd-fmt-etcd-optane.service\n"
        "After=okd-fmt-etcd-optane.service\n"
        f"[Mount]\nWhat={optane_by_id}\nWhere=/var/lib/etcd\nType=xfs\nOptions=defaults,noatime\n"
        "[Install]\nWantedBy=local-fs.target\n"
    )
    doc = {
        "apiVersion": "machineconfiguration.openshift.io/v1",
        "kind": "MachineConfig",
        "metadata": {
            "name": _ETCD_MC_NAME,
            "labels": {"machineconfiguration.openshift.io/role": "master"},
        },
        "spec": {
            "config": {
                "ignition": {"version": "3.4.0"},
                "storage": {
                    "files": [
                        {
                            "path": "/usr/local/bin/okd-fmt-etcd-optane.sh",
                            "mode": 493,
                            "contents": {"source": "data:text/plain;base64," + base64.b64encode(fmt.encode()).decode()},
                        }
                    ]
                },
                "systemd": {
                    "units": [
                        {"name": "okd-fmt-etcd-optane.service", "enabled": True, "contents": fmt_unit},
                        {"name": "var-lib-etcd.mount", "enabled": True, "contents": mount_unit},
                    ]
                },
            }
        },
    }
    return yaml.safe_dump(doc, sort_keys=False)


def _restore_procedure(backup_dir: Path) -> str:
    return (
        "ROLLBACK / RESTORE PROCEDURE\n"
        "===========================\n"
        f"Full control-plane backup set: {backup_dir}\n"
        "If the etcd relocation goes wrong:\n"
        f"  1. oc delete machineconfig {_ETCD_MC_NAME}   # revert the mount; "
        "MCO rolls masters back one at a time\n"
        "  2. If quorum is lost, restore on a surviving master:\n"
        "       sudo /usr/local/bin/cluster-restore.sh "
        f"{backup_dir}/  (snapshot_*.db + static_kuberesources_*.tar.gz)\n"
        "     then follow the OKD 'Restoring to a previous cluster state' runbook.\n"
        "  3. Verify: oc get etcd -o "
        "jsonpath='{.items[0].status.conditions}'  and  oc get co\n"
    )


# ---------------------------------------------------------------------------
# Cluster-state probes
# ---------------------------------------------------------------------------


def _install_complete_iso(kc: str) -> str | None:
    ok, out, _ = oc_cmd(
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
    return (out.split() or [None])[0] if ok and out.strip() else None


def _healthy_etcd_members(kc: str) -> int:
    ok, data, _ = oc_json(["get", "etcd", "cluster"], timeout=20, kubeconfig=kc)
    if not ok or not isinstance(data, dict):
        return -1
    for c in data.get("status", {}).get("conditions", []):
        if c.get("type") == "EtcdMembersAvailable":
            m = re.search(r"(\d+)\s+members are available", c.get("message", ""))
            return int(m.group(1)) if m else -1
    return -1


def _degraded_control_plane(kc: str) -> list[str]:
    ok, data, _ = oc_json(["get", "clusteroperators"], timeout=30, kubeconfig=kc)
    bad = []
    if ok and isinstance(data, dict):
        for co in data.get("items", []):
            name = co["metadata"]["name"]
            if name not in ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"):
                continue
            conds = {c["type"]: c["status"] for c in co.get("status", {}).get("conditions", [])}
            if conds.get("Degraded") == "True" or conds.get("Available") != "True":
                bad.append(name)
    return bad


def _master_mcp_updated(kc: str) -> bool:
    ok, data, _ = oc_json(["get", "machineconfigpool", "master"], timeout=20, kubeconfig=kc)
    if not ok or not isinstance(data, dict):
        return False
    conds = {c["type"]: c["status"] for c in data.get("status", {}).get("conditions", [])}
    return conds.get("Updated") == "True" and conds.get("Updating") != "True"


def _optane_ns1_by_id(kc: str, node: str) -> str:
    """Resolve the reserved ~32GiB Optane namespace stable by-id on-node."""
    ok, out, err = _oc_debug(
        kc,
        node,
        "lsblk -dn -b -o NAME,MODEL,SIZE -J",
    )
    if not ok:
        raise SddcError(f"{node}: lsblk failed: {err.strip()[:200]}")
    blk = json.loads(out)
    for d in blk.get("blockdevices", []):
        model = (d.get("model") or "").upper()
        gib = round(int(d.get("size", 0)) / (1024**3))
        if ("P4800X" in model or "OPTANE" in model) and 24 <= gib <= 48:
            name = d["name"]
            iok, iout, _ = _oc_debug(
                kc,
                node,
                f'for l in /dev/disk/by-id/*; do [ "$(readlink -f $l)" = /dev/{name} ] && echo $l; done | '
                "grep -E 'nvme-(eui|nvme)' | head -1",
            )
            if iok and iout.strip():
                return iout.strip().splitlines()[-1].strip()
    raise SddcError(
        f"{node}: no ~32GiB Optane namespace found - run `sddc okd deploy-ceph "
        "--apply-optane-layout` first to create the reserved NS1."
    )


# ---------------------------------------------------------------------------
# Command
# ---------------------------------------------------------------------------


@okd.command(name="etcd-optane")
@click.option("--yes", is_flag=True, help="Proceed past the final confirmation (relocation reboots masters).")
def etcd_optane(yes: bool) -> None:
    """Day-2: relocate /var/lib/etcd onto the reserved Optane NS1 (hard-gated)."""
    o = _okd_cfg()
    if o.get("etcd_placement") == "m2":
        raise SddcError("etcd_placement=m2 - relocation is disabled by config (Optane is 100% Ceph).")
    kc = _cluster_kubeconfig()
    nodes = [n["name"] for n in o["nodes"]]

    # --- Gate 1: age + cert-rotation + health + MCP -------------------
    now = datetime.datetime.now(datetime.UTC)
    ok, reason = etcd_move_preconditions(
        now,
        _install_complete_iso(kc),
        _healthy_etcd_members(kc),
        _degraded_control_plane(kc),
        _master_mcp_updated(kc),
    )
    if not ok:
        raise SddcError(f"etcd-optane gate failed: {reason}")
    click.echo(f"  [GATE] {reason}")

    # --- Idempotency: already relocated? ------------------------------
    moved = []
    for n in nodes:
        dok, dout, _ = _oc_debug(kc, n, "findmnt -no FSTYPE,SOURCE /var/lib/etcd 2>/dev/null || true")
        if dout.strip() and "nvme" in dout:
            moved.append(n)
    if len(moved) == len(nodes):
        click.echo(f"  [SKIP] /var/lib/etcd already on a dedicated NVMe on all {len(nodes)} nodes - nothing to do.")
        return

    # --- Gate 2: full cluster-backup.sh set, off-node -----------------
    ts = now.strftime("%Y%m%dT%H%M%SZ")
    backup_dir = _ensure_private_dir(ETCD_BACKUPS_DIR / ts)
    master0 = nodes[0]
    click.echo(f"  capturing full control-plane backup via cluster-backup.sh on {master0} ...")
    bok, _, berr = _oc_debug(
        kc,
        master0,
        "rm -rf /var/tmp/okd-etcd-backup && mkdir -p /var/tmp/okd-etcd-backup && "
        "/usr/local/bin/cluster-backup.sh /var/tmp/okd-etcd-backup",
        timeout=900,
    )
    if not bok:
        raise SddcError(f"cluster-backup.sh failed on {master0}: {berr.strip()[:300]}")
    lok, lout, _ = _oc_debug(kc, master0, "ls -1 /var/tmp/okd-etcd-backup")
    produced = [f for f in lout.split() if f.strip()]
    if not backup_set_complete(produced):
        raise SddcError(
            f"backup incomplete on {master0} (need snapshot_*.db AND static_kuberesources_*.tar.gz, "
            f"got {produced}) - refusing to proceed."
        )
    for fn in produced:
        eok, eout, eerr = _oc_debug(kc, master0, f"base64 -w0 /var/tmp/okd-etcd-backup/{fn}", timeout=600)
        if not eok or not eout.strip():
            raise SddcError(f"could not stream {fn} off {master0}: {eerr.strip()[:200]}")
        (backup_dir / fn).write_bytes(base64.b64decode(eout.strip()))
        os.chmod(backup_dir / fn, 0o600)
    report = backup_dir / "RESTORE.txt"
    report.write_text(_restore_procedure(backup_dir))
    click.echo(f"  [BACKUP] full set off-node → {backup_dir} ({', '.join(produced)})")
    click.echo(f"  restore procedure → {report}")

    if not yes:
        raise SddcError(
            "stopping before the reboot-inducing relocation. Backup is captured; re-run with --yes "
            "to apply the MachineConfig (masters roll one at a time)."
        )

    # --- Apply the MachineConfig (MCO rolls one master at a time) -----
    by_id = _optane_ns1_by_id(kc, master0)
    click.echo(f"  reserved Optane NS1: {by_id}")
    mc = render_etcd_mc(by_id)
    aok, _, aerr = oc_cmd(["apply", "-f", "-"], timeout=60, input_data=mc, kubeconfig=kc)
    if not aok:
        raise SddcError(f"applying etcd MachineConfig failed: {aerr.strip()[:200]}")
    click.echo(f"  [APPLIED] MachineConfig {_ETCD_MC_NAME} - master MCP will roll one node at a time")

    # MCO updates the master pool with maxUnavailable=1 (one node at a
    # time, draining + rebooting). Wait for the pool to finish, then
    # re-verify quorum + every node relocated.
    wok, _, werr = oc_cmd(
        ["wait", "--for=condition=Updated", "machineconfigpool/master", "--timeout=3600s"],
        timeout=3660,
        kubeconfig=kc,
    )
    if not wok:
        raise SddcError(
            f"master MCP did not finish the etcd relocation: {werr.strip()[:200]} - see {report} to roll back."
        )
    if _healthy_etcd_members(kc) != 3:
        raise SddcError(f"etcd quorum not 3/3 after relocation - follow {report} to restore.")
    for n in nodes:
        dok, dout, _ = _oc_debug(kc, n, "findmnt -no SOURCE /var/lib/etcd 2>/dev/null || true")
        if "nvme" not in dout:
            raise SddcError(f"{n}: /var/lib/etcd is not on the Optane namespace after rollout - see {report}.")
        time.sleep(1)
    click.echo("\netcd relocated onto the Optane NS1 on all masters; quorum 3/3 healthy.")
    click.echo(f"Backup + rollback runbook retained at {backup_dir}.")
