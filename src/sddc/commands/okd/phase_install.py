"""P2-P7 - gen-iso, boot, wait-bootstrap, approve-csrs, wait-install, post-install."""

from __future__ import annotations

import os
import shutil
import time

import click

from sddc.commands.okd._core import (
    AGENT_DIR,
    AUTH_DIR,
    OKD_NODE_HOSTNAMES,
    SDDC_OKD_DIR,
    _bmc_client,
    _cluster_kubeconfig,
    _ensure_private_dir,
    _inputs_hash,
    _kubeconfig,
    _okd_cfg,
    _publish_iso,
    _require_lock,
)
from sddc.commands.okd._group import okd
from sddc.commands.okd._helpers import _classify_csr, _expected_node_identities
from sddc.commands.okd._render import render_agent_config, render_install_config
from sddc.config import load_nodes
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.openshift import oc_adm, oc_cmd, oc_json, openshift_install_cmd


@okd.command(name="gen-iso")
@click.option("--force", is_flag=True, help="Rebuild even if the ISO + inputs hash already match.")
def gen_iso(force: bool) -> None:
    """P2: render install/agent config and build the agent ISO (idempotent).

    \b
    Idempotent on a hash of (install-config + agent-config + OKD
    version): an unchanged input set is a no-op unless --force. The
    rendered configs are persisted (pull secret scrubbed) for audit;
    openshift-install consumes its inputs so the build runs in a scratch
    dir and the ISO is moved to a stable path.
    """
    _ensure_private_dir(SDDC_OKD_DIR)
    _ensure_private_dir(AGENT_DIR)
    lock = _require_lock()
    o = _okd_cfg()

    install_cfg = render_install_config(o)
    agent_cfg = render_agent_config(o)
    want = _inputs_hash(install_cfg, agent_cfg, lock["okd_version"])

    iso_path = AGENT_DIR / "agent.x86_64.iso"
    hash_file = AGENT_DIR / ".inputs-sha256"
    if iso_path.exists() and hash_file.exists() and hash_file.read_text().strip() == want and not force:
        click.echo(f"agent ISO already current (inputs unchanged): {iso_path} - use --force to rebuild.")
        return

    build = AGENT_DIR / "build"
    if build.exists():
        shutil.rmtree(build)
    _ensure_private_dir(build)
    (build / "install-config.yaml").write_text(install_cfg)
    (build / "agent-config.yaml").write_text(agent_cfg)

    click.echo(f"Building agent ISO (OKD {lock['okd_version']}) ...")
    ok, out, err = openshift_install_cmd(
        ["agent", "create", "image", "--dir", str(build)],
        timeout=1800,
    )
    if not ok:
        raise SddcError(f"openshift-install agent create image failed: {(err or out).strip()[:400]}")
    produced = build / "agent.x86_64.iso"
    if not produced.exists():
        raise SddcError(f"installer reported success but {produced} is missing")
    produced.replace(iso_path)

    # Persist scrubbed copies for audit (never the real pull secret).
    secret = get_credential("OKD_PULL_SECRET")
    scrubbed = install_cfg.replace(secret, "***REDACTED***") if secret else install_cfg
    (AGENT_DIR / "install-config.rendered.yaml").write_text(scrubbed)
    (AGENT_DIR / "agent-config.rendered.yaml").write_text(agent_cfg)
    hash_file.write_text(want + "\n")
    # Keep `build/` - it is the installer state + auth dir that
    # `wait-bootstrap` / `wait-install` re-attach to and P6 copies
    # auth/kubeconfig from. Only ever wiped on an intentional rebuild.
    click.echo(f"agent ISO → {iso_path} (state dir: {build})")


@okd.command()
def boot() -> None:
    """P3: SMC virtual-media mount the agent ISO + boot-once-CD all 3 nodes.

    \b
    Idempotent: re-mounting / re-asserting boot-once + power-cycling is
    safe. Reuses the proven Supermicro OEM virtual-media flow from
    `sddc virtual-media`.
    """
    from sddc import REDFISH_RESET_ACTION, REDFISH_SYSTEMS
    from sddc.commands.virtual_media import (
        _find_smc_cfg,
        _get_vm_base,
        _parse_iso_url,
    )

    o = _okd_cfg()
    url = _publish_iso(o)
    click.echo(f"Serving agent ISO at {url}")

    nodes = {n.hostname: n for n in load_nodes()}
    for entry in o["nodes"]:
        hn = next(
            (h for h in OKD_NODE_HOSTNAMES if nodes.get(h) and nodes[h].os_hostname == entry["name"]),
            None,
        )
        node = nodes.get(hn) if hn else None
        if node is None:
            raise SddcError(f"{entry['name']} not found in nodes.json")
        click.echo(f"\n=== {entry['name']} ({node.console_ip}) ===")
        client = _bmc_client(node)

        vm_base = _get_vm_base(client)
        cfg_uri = _find_smc_cfg(client, vm_base)
        if not cfg_uri:
            raise SddcError(f"{entry['name']}: no Supermicro OEM virtual-media endpoint found")
        host, path = _parse_iso_url(url)
        try:
            client.post(cfg_uri + "/Actions/IsoConfig.UnMount", {})
        except Exception:
            pass
        client.patch(cfg_uri, {"Host": host, "Path": path})
        client.post(cfg_uri + "/Actions/IsoConfig.Mount", {})
        click.echo(f"  mounted {url}")

        client.patch(
            REDFISH_SYSTEMS,
            {"Boot": {"BootSourceOverrideTarget": "Cd", "BootSourceOverrideEnabled": "Once"}},
        )
        state = (client.get(REDFISH_SYSTEMS).get("PowerState") or "").lower()
        reset = "On" if state == "off" else "ForceRestart"
        client.post(REDFISH_RESET_ACTION, {"ResetType": reset})
        click.echo(f"  boot-once=CD, power {reset}")

    click.echo("\nAll 3 nodes booting the agent ISO. Next: `sddc okd wait-bootstrap`.")


@okd.command(name="wait-bootstrap")
@click.option("--timeout", default=3600, show_default=True, type=int, help="Max seconds to wait.")
def wait_bootstrap(timeout: int) -> None:
    """P4: block until the agent installer reports bootstrap-complete.

    Re-runnable: the agent installer's wait-for is itself a poll, so a
    second invocation simply re-attaches to the same bring-up.
    """
    build = AGENT_DIR / "build"
    if not (build / "auth").exists():
        raise SddcError("no installer state dir - run `sddc okd gen-iso` then `sddc okd boot` first.")
    click.echo("Waiting for agent bootstrap-complete (master-0 is the in-place bootstrap) ...")
    ok, out, err = openshift_install_cmd(
        ["agent", "wait-for", "bootstrap-complete", "--dir", str(build)],
        timeout=timeout,
    )
    tail = (out or "")[-600:] + (err or "")[-600:]
    if not ok:
        raise SddcError(f"bootstrap did not complete within {timeout}s - tail:\n{tail.strip()}")
    click.echo("bootstrap-complete. Next: `sddc okd approve-csrs` then `sddc okd wait-install`.")


@okd.command(name="approve-csrs")
@click.option("--timeout", default=1800, show_default=True, type=int, help="Max seconds for 3 nodes Ready.")
def approve_csrs(timeout: int) -> None:
    """P5: identity-validated kubelet CSR approval (runs BEFORE install).

    \b
    On bare-metal OKD some operators block until kubelet client+serving
    CSRs are approved, so this MUST precede `wait-install`. Client CSRs
    are approved first, then serving CSRs - each ONLY if its signer,
    requestor, group, CN and (for serving) every SAN match the 3
    expected hosts from cluster-config. ANY non-matching CSR is a hard
    failure (never an auto-approve). Loops until exactly the 3 expected
    nodes are Ready.
    """
    kc = _kubeconfig()
    o = _okd_cfg()
    ids = _expected_node_identities(o)
    expected = set(ids)
    deadline = time.time() + timeout
    approved: set[str] = set()

    while True:
        ok, data, err = oc_json(["get", "csr"], timeout=30, kubeconfig=kc)
        if not ok or not isinstance(data, dict):
            raise SddcError(f"cannot list CSRs: {err.strip()[:200]}")
        pending = [
            c
            for c in data.get("items", [])
            if not (c.get("status") or {}).get("certificate")
            and not any(
                cond.get("type") in ("Approved", "Denied") for cond in (c.get("status") or {}).get("conditions", [])
            )
        ]

        # Client CSRs first, then serving (documented ordering).
        for phase in ("client", "serving"):
            for c in pending:
                name = c["metadata"]["name"]
                if name in approved:
                    continue
                decision, reason = _classify_csr(c, ids)
                if decision == "reject":
                    raise SddcError(
                        f"refusing CSR {name}: {reason} - an unexpected kubelet/serving request is a "
                        "hard failure (no blanket approve)."
                    )
                if decision != phase:
                    continue
                aok, _, aerr = oc_adm(["certificate", "approve", name], timeout=30, kubeconfig=kc)
                if not aok:
                    raise SddcError(f"approve {name} failed: {aerr.strip()[:200]}")
                approved.add(name)
                click.echo(f"  [APPROVED] {name} - {reason}")

        nok, nodes_data, _ = oc_json(["get", "nodes"], timeout=30, kubeconfig=kc)
        ready = set()
        if nok and isinstance(nodes_data, dict):
            for n in nodes_data.get("items", []):
                nm = n["metadata"]["name"]
                conds = {c["type"]: c["status"] for c in n.get("status", {}).get("conditions", [])}
                if conds.get("Ready") == "True":
                    ready.add(nm)
        if expected.issubset(ready):
            click.echo(f"\nAll {len(expected)} expected nodes Ready: {sorted(ready)}")
            click.echo("Next: `sddc okd wait-install`.")
            return
        if time.time() > deadline:
            raise SddcError(
                f"only {sorted(ready & expected)} of {sorted(expected)} Ready after {timeout}s "
                f"({len(approved)} CSRs approved) - investigate the un-Ready node(s)."
            )
        time.sleep(15)


@okd.command(name="wait-install")
@click.option("--timeout", default=5400, show_default=True, type=int, help="Max seconds to wait.")
def wait_install(timeout: int) -> None:
    """P6: wait for install-complete, then persist kubeconfig + kubeadmin.

    Re-runnable. Reachable only because P5 approved the kubelet CSRs.
    """
    build = AGENT_DIR / "build"
    if not (build / "auth").exists():
        raise SddcError("no installer state dir - run gen-iso/boot/approve-csrs first.")
    click.echo("Waiting for agent install-complete ...")
    ok, out, err = openshift_install_cmd(
        ["agent", "wait-for", "install-complete", "--dir", str(build)],
        timeout=timeout,
    )
    if not ok:
        tail = ((out or "")[-600:] + (err or "")[-600:]).strip()
        raise SddcError(f"install did not complete within {timeout}s - tail:\n{tail}")

    _ensure_private_dir(AUTH_DIR)
    for fn in ("kubeconfig", "kubeadmin-password"):
        src = build / "auth" / fn
        if src.exists():
            dst = AUTH_DIR / fn
            dst.write_bytes(src.read_bytes())
            os.chmod(dst, 0o600)

    kc = str(AUTH_DIR / "kubeconfig")
    vok, vout, _ = oc_cmd(["get", "clusterversion", "version"], timeout=30, kubeconfig=kc)
    if not vok:
        raise SddcError("install-complete reported but the persisted kubeconfig does not work yet.")
    click.echo(f"install-complete. Auth persisted → {AUTH_DIR} (0600).")
    click.echo("Next: `sddc okd post-install`.")


@okd.command(name="post-install")
def post_install() -> None:
    """P7: assert compact (schedulable masters) + set registry Managed.

    \b
    Idempotent no-op if already so. Image-registry STORAGE is attached
    later by `sddc okd deploy-ceph` (CephFS) - here we only flip
    managementState to Managed so the operator stops being Removed.
    """
    kc = _cluster_kubeconfig()
    o = _okd_cfg()
    expected = {n["name"] for n in o["nodes"]}

    ok, data, err = oc_json(["get", "nodes"], timeout=30, kubeconfig=kc)
    if not ok or not isinstance(data, dict):
        raise SddcError(f"cannot list nodes: {err.strip()[:200]}")
    unschedulable = []
    for n in data.get("items", []):
        nm = n["metadata"]["name"]
        if nm not in expected:
            continue
        taints = n.get("spec", {}).get("taints", []) or []
        if any(t.get("key") == "node-role.kubernetes.io/master" and t.get("effect") == "NoSchedule" for t in taints):
            unschedulable.append(nm)
    if unschedulable:
        raise SddcError(
            f"compact cluster requires schedulable control-plane, but {unschedulable} still carry the "
            "master NoSchedule taint - check the install (compute replicas must be 0)."
        )
    click.echo(f"  [PASS] all {len(expected)} control-plane nodes are schedulable (compact)")

    ok, cfg, err = oc_json(["get", "configs.imageregistry.operator.openshift.io", "cluster"], timeout=30, kubeconfig=kc)
    state = cfg.get("spec", {}).get("managementState") if ok and isinstance(cfg, dict) else None
    if state == "Managed":
        click.echo("  [SKIP] image-registry already Managed")
    else:
        pok, _, perr = oc_cmd(
            [
                "patch",
                "configs.imageregistry.operator.openshift.io",
                "cluster",
                "--type=merge",
                "-p",
                '{"spec":{"managementState":"Managed"}}',
            ],
            timeout=30,
            kubeconfig=kc,
        )
        if not pok:
            raise SddcError(f"could not set image-registry Managed: {perr.strip()[:200]}")
        click.echo("  [DONE] image-registry managementState=Managed (storage attached in deploy-ceph)")

    click.echo("\npost-install complete. Next: `sddc okd capacity-policy` then `sddc okd deploy-ceph`.")
