"""sddc dapo runner - the amd64 dap-runner Incus VM lifecycle commands.

Split out of the original single-file ``sddc.commands.dapo`` module.
Behaviour, docstrings and comments are unchanged.
"""

from __future__ import annotations

from pathlib import Path

import click

from sddc.output import SddcError
from sddc.tools.incus import incus_cmd
from sddc.tools.talosctl import cluster_kubeconfig

from ._core import (
    DEFAULT_DAP_CLUSTER,
    RUNNER_NAME,
    SDDC_DAP_DIR,
    _runner_status_dict,
    _runner_type,
)
from ._group import runner


@runner.command(name="status")
def runner_status() -> None:
    """Report dap-runner state. OK only when it is a running VM."""
    inst = _runner_status_dict()
    if not inst:
        raise SddcError(f"{RUNNER_NAME} does not exist - run `sddc dapo runner up`.")
    rtype = inst.get("type")
    rstate = inst.get("status")
    click.echo(f"{RUNNER_NAME}: type={rtype} status={rstate}")
    if rtype != "virtual-machine":
        raise SddcError(
            f"VM-only contract violated: {RUNNER_NAME} is type={rtype!r}, expected "
            "'virtual-machine'. Destroy it (`sddc dapo runner down --destroy`) and "
            "re-create with `sddc dapo runner up`."
        )
    if rstate != "Running":
        raise SddcError(f"{RUNNER_NAME} is a VM but not Running (status={rstate}).")
    click.echo("OK (running virtual-machine)")


@runner.command(name="up")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--target", default="node1", show_default=True, help="Incus host node.")
@click.option("--pool", default="linstor-pool", show_default=True, help="Incus storage pool.")
def runner_up(cluster: str, target: str, pool: str) -> None:
    """Create (idempotent) the amd64 dap-runner VM and provision its toolchain.

    Attaches the management network via the proven ``bridged-mgmt``
    Incus profile (parent bridge ``mgmt`` - the same one every Talos VM
    uses), so the runner reaches registry.sddc.info / the cluster /
    the internet. DHCP IP from the lab dnsmasq (no brittle static
    device override).
    """
    rtype = _runner_type()
    if rtype == "container":
        raise SddcError(
            f"{RUNNER_NAME} exists as a CONTAINER - the VM-only contract forbids "
            "'fixing' it in place. Run `sddc dapo runner down --destroy` first."
        )
    if rtype == "virtual-machine":
        click.echo(f"{RUNNER_NAME} already exists as a VM - ensuring it is running.")
        incus_cmd(["start", RUNNER_NAME], timeout=60)
    else:
        click.echo(f"Launching {RUNNER_NAME} VM on {target} ({pool}, 8 vCPU / 16 GiB / 400 GiB)...")
        # Mirror the proven create-vms sequence: init (root pool via
        # --storage) → size the root device + apply_quota → start. The
        # `-d root,size=,pool=` one-shot form is parsed wrong by this
        # incus version.
        import time as _t

        init_args = [
            "init",
            "images:ubuntu/24.04/cloud",
            RUNNER_NAME,
            "--vm",
            "--target",
            target,
            "--storage",
            pool,
            "-p",
            "default",
            "-p",
            "bridged-mgmt",
            "-c",
            "limits.cpu=8",
            "-c",
            "limits.memory=16GiB",
        ]
        # Same transient LINSTOR clone race as talos create-vms
        # (non-UpToDate / cloning resource definition / ApiCallError) -
        # retry with backoff until a deadline.
        transient = ("non-UpToDate", "cloning resource definition", "ApiCallError")
        deadline = _t.time() + 600
        while True:
            ok, _, stderr = incus_cmd(init_args, timeout=300)
            if ok:
                break
            err = stderr.strip()
            if any(s in err for s in transient) and _t.time() < deadline:
                click.echo("    ...LINSTOR image clone not ready, waiting 30s...")
                _t.sleep(30)
                continue
            raise SddcError(f"Failed to init {RUNNER_NAME} VM: {err}")
        ok, _, stderr = incus_cmd(
            ["config", "device", "set", RUNNER_NAME, "root", "size=400GiB"],
            timeout=30,
        )
        if not ok:
            click.echo(f"  WARNING: could not set root size: {stderr.strip()}")
        incus_cmd(["config", "set", RUNNER_NAME, "volatile.root.apply_quota", "true"], timeout=15)

        # PERF: collapse the runner's LINSTOR volume to a single diskful
        # replica on its own node. The runner is a disposable image
        # loader; with DRBD replication it runs *diskless* on its host and
        # every write goes synchronously to remote replicas over a
        # 1 GbE-class fabric (~48 MB/s) - which cannot finish the EO
        # loader's hard-coded 2400 s deadline. Pinning one diskful replica
        # locally makes all I/O hit node-local NVMe (~14x faster). Done
        # while the VM is stopped (the volume already exists post-init) so
        # the DRBD retopology is safe. Idempotent.
        from sddc.commands.linstor import pin_diskful_local

        click.echo(f"Pinning {RUNNER_NAME} volume to one diskful replica on {target}...")
        pok, pdetail = pin_diskful_local(RUNNER_NAME, target, storage_pool="nvme-pool", echo=click.echo)
        if pok:
            click.echo(f"  storage: local diskful on {target} ({pdetail})")
        else:
            click.echo(
                f"  WARNING: diskful-local pin incomplete ({pdetail}); the DAP "
                "image loader will likely miss its 2400s deadline - fix this "
                "before re-running `sddc dapo install`."
            )

        ok, _, stderr = incus_cmd(["start", RUNNER_NAME], timeout=120)
        if not ok:
            raise SddcError(f"Failed to start {RUNNER_NAME} VM: {stderr.strip()}")

    # Hard re-assert the VM-only contract before doing any more work.
    if _runner_type() != "virtual-machine":
        raise SddcError(f"{RUNNER_NAME} is not a virtual-machine after create - aborting.")

    # Wait for the guest agent / exec to come up (bounded; no shell loop).
    import time as _time

    deadline = _time.time() + 240
    while _time.time() < deadline:
        ok, _, _ = incus_cmd(["exec", RUNNER_NAME, "--", "true"], timeout=15)
        if ok:
            break
        _time.sleep(10)
    else:
        raise SddcError(f"{RUNNER_NAME} VM never became exec-ready (cloud-init still running?).")

    click.echo("Installing toolchain (docker, jq, helm, kubectl) inside the VM...")
    # Resumable + checksum-verified downloads with an inline retry, so a flaky
    # link does not abort the VM toolchain install (and a tampered/partial helm
    # or kubectl binary is rejected by sha256sum -c).
    provision = (
        "set -euo pipefail; export DEBIAN_FRONTEND=noninteractive; "
        'retry(){ n=0; until "$@"; do n=$((n+1)); [ $n -ge 5 ] && return 1; '
        'echo "retry $n: $*"; sleep $((n*3)); done; }; '
        'dl(){ retry curl -fSL -C - --retry 3 --retry-all-errors --connect-timeout 30 -o "$2" "$1"; }; '
        "retry apt-get update -qq; "
        "retry apt-get install -y -qq docker.io jq curl ca-certificates apache2-utils; "
        "systemctl enable --now docker; "
        # DAP's install-upgrade.sh hard-gates Helm to 3.12.x / 4.0.x
        # (arch-report's proven version is 3.12.3). 3.18 is rejected.
        "HU=https://get.helm.sh/helm-v3.12.3-linux-amd64.tar.gz; "
        'dl "$HU" /tmp/helm.tgz; '
        'echo "$(retry curl -fsSL "$HU.sha256sum")  /tmp/helm.tgz" | sha256sum -c -; '
        "tar -xz -C /tmp -f /tmp/helm.tgz; "
        "install -m0755 /tmp/linux-amd64/helm /usr/local/bin/helm; "
        "KU=https://dl.k8s.io/release/v1.34.3/bin/linux/amd64/kubectl; "
        'dl "$KU" /usr/local/bin/kubectl; '
        'echo "$(retry curl -fsSL "$KU.sha256")  /usr/local/bin/kubectl" | sha256sum -c -; '
        "chmod +x /usr/local/bin/kubectl; "
        "uname -m"
    )
    ok, stdout, stderr = incus_cmd(["exec", RUNNER_NAME, "--", "bash", "-lc", provision], timeout=600)
    if not ok:
        raise SddcError(f"Runner toolchain install failed: {stderr.strip()[:400]}")
    arch = stdout.strip().splitlines()[-1] if stdout.strip() else "?"
    if arch != "x86_64":
        raise SddcError(f"Runner VM arch is {arch!r}, expected x86_64 (Dell images are amd64-only).")

    # Push the dap-staging kubeconfig + CA so the loader/helm can reach
    # the cluster + trust the in-cluster registry.
    kube = cluster_kubeconfig(None if cluster == "lab-current" else cluster)
    if Path(kube).exists():
        incus_cmd(["exec", RUNNER_NAME, "--", "mkdir", "-p", "/root/.kube"], timeout=15)
        incus_cmd(["file", "push", str(kube), f"{RUNNER_NAME}/root/.kube/config"], timeout=60)
        click.echo(f"  pushed kubeconfig ({kube})")
    ca = SDDC_DAP_DIR / f"{cluster}-ca.crt"
    if ca.exists():
        incus_cmd(
            ["file", "push", str(ca), f"{RUNNER_NAME}/usr/local/share/ca-certificates/sddc-dap-ca.crt"],
            timeout=30,
        )
        incus_cmd(["exec", RUNNER_NAME, "--", "update-ca-certificates"], timeout=60)
        click.echo(f"  pushed + trusted CA ({ca})")

    click.echo(f"{RUNNER_NAME} VM ready (amd64, docker+helm+kubectl). `sddc dapo runner status` to verify.")


@runner.command(name="down")
@click.option("--destroy", is_flag=True, help="Delete the VM (default: just stop it).")
def runner_down(destroy: bool) -> None:
    """Stop (default) or destroy the dap-runner VM."""
    if not _runner_status_dict():
        click.echo(f"{RUNNER_NAME} does not exist - nothing to do.")
        return
    if destroy:
        ok, _, stderr = incus_cmd(["delete", RUNNER_NAME, "--force"], timeout=60)
        if not ok:
            raise SddcError(f"Failed to destroy {RUNNER_NAME}: {stderr.strip()}")
        click.echo(f"{RUNNER_NAME} destroyed.")
    else:
        ok, _, stderr = incus_cmd(["stop", RUNNER_NAME], timeout=60)
        if not ok and "already stopped" not in stderr.lower():
            raise SddcError(f"Failed to stop {RUNNER_NAME}: {stderr.strip()}")
        click.echo(f"{RUNNER_NAME} stopped (kept for future upgrades; --destroy to remove).")
