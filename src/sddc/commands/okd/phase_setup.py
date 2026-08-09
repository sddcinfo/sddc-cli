"""P0/P1 - bootstrap-tools, preflight, config-init."""

from __future__ import annotations

import datetime
import ipaddress
import json
import os
from pathlib import Path

import click

from sddc.commands.okd._core import (
    OKD_CLUSTER,
    OKD_NODE_HOSTNAMES,
    SDDC_OKD_DIR,
    VERSIONS_LOCK,
    _bmc_client,
    _deep_merge_keep,
    _default_okd_block,
    _ensure_private_dir,
    _have_bmc_creds,
    _manifest_image_refs,
    _redfish_nvme_drives,
    dns_forward,
    dns_ptr,
    ip_in,
    ip_responds_to_ping,
    load_okd_matrix,
    matrix_image_refs,
    select_matrix_row,
)
from sddc.commands.okd._group import okd
from sddc.config import DEFAULT_CONFIG_DIR, load_cluster_config, load_nodes
from sddc.creds import get_credential
from sddc.output import SddcError
from sddc.tools.openshift import (
    OKD_BIN_DIR,
    download_client_tarball,
    extract_installer,
    resolve_image_digest,
)


@okd.command(name="bootstrap-tools")
@click.option("--okd-version", default=None, help="Matrix row to build (default: matrix default_okd).")
@click.option("--refresh", is_flag=True, help="Re-resolve even if versions.lock.json exists.")
def bootstrap_tools(okd_version: str | None, refresh: bool) -> None:
    """P0: pin oc + matching openshift-install, digest-pin every image.

    \b
    Idempotent. Steps:
      1. Select the okd-matrix.json row (committed, reviewed - no
         runtime 'latest').
      2. Download + sha256-verify the OKD client tarball → ~/.sddc/okd/bin
         (bootstrap `oc`; resolves the oc chicken-and-egg).
      3. `oc adm release extract` the matching openshift-install from the
         DIGEST-pinned release image.
      4. Resolve EVERY referenced container image (matrix + fetched
         operator manifests) to an immutable repo@sha256 - reject any
         that stays a mutable tag - and write versions.lock.json.
    """
    _ensure_private_dir(SDDC_OKD_DIR)
    _ensure_private_dir(OKD_BIN_DIR)

    if VERSIONS_LOCK.exists() and not refresh:
        click.echo(f"versions.lock.json already present: {VERSIONS_LOCK} - use --refresh to rebuild.")
        return

    matrix = load_okd_matrix()
    row_name, row = select_matrix_row(matrix, okd_version)
    okd_meta = row.get("okd", {})
    click.echo(f"=== OKD {row_name} (SCOS {okd_meta.get('scos', '?')}, k8s {okd_meta.get('kubernetes', '?')}) ===")

    # --- Step 2: bootstrap oc (HARD sha256 gate) -----------------------
    client_url = okd_meta.get("client_url")
    if not client_url:
        raise SddcError(f"matrix row {row_name} has no okd.client_url")
    click.echo(f"Bootstrapping oc/kubectl from {client_url} ...")
    ok, detail = download_client_tarball(client_url, OKD_BIN_DIR, okd_meta.get("client_sha256", ""))
    if not ok:
        raise SddcError(f"client bootstrap failed - {detail}")
    click.echo(f"  [PASS] {detail}")

    # --- Step 3: matching installer from the pinned release digest -----
    release_image = okd_meta.get("release_image", "")
    rok, release_ref = resolve_image_digest(release_image)
    if not rok:
        raise SddcError(f"cannot digest-pin release image - {release_ref}")
    click.echo(f"Extracting openshift-install from {release_ref} ...")
    iok, idetail = extract_installer(release_ref, OKD_BIN_DIR)
    if not iok:
        raise SddcError(f"installer extract failed - {idetail}")
    click.echo(f"  [PASS] {idetail}")

    # --- Step 4: digest-pin EVERY image (reject mutable tags) ----------
    click.echo("Resolving every referenced image to an immutable digest ...")
    to_resolve: dict[str, str] = dict(matrix_image_refs(row))
    to_resolve["okd.release"] = release_ref  # already pinned
    for comp in ("metallb", "kubevirt", "cdi"):
        meta = row.get(comp, {})
        for key in ("manifest_url", "operator_url", "cr_url"):
            if meta.get(key):
                for i, ref in enumerate(_manifest_image_refs(meta[key])):
                    to_resolve[f"{comp}.{key}.{i}"] = ref

    resolved: dict[str, str] = {}
    unpinned: list[str] = []
    for key, ref in sorted(to_resolve.items()):
        rok, pinned = resolve_image_digest(ref)
        if rok and "@sha256:" in pinned:
            resolved[key] = pinned
            click.echo(f"  [PASS] {key}: {pinned}")
        else:
            unpinned.append(f"{key}={ref} ({pinned})")
            click.echo(f"  [FAIL] {key}: {ref}")
    if unpinned:
        raise SddcError(
            "refusing to proceed with mutable image tag(s) - every image must pin to a digest:\n  "
            + "\n  ".join(unpinned)
        )

    lock = {
        "generated": datetime.datetime.now(datetime.UTC).isoformat(),
        "okd_version": row_name,
        "matrix_row": row,
        "images": resolved,
    }
    VERSIONS_LOCK.write_text(json.dumps(lock, indent=2) + "\n")
    os.chmod(VERSIONS_LOCK, 0o600)
    click.echo(f"\nversions.lock.json → {VERSIONS_LOCK} ({len(resolved)} images pinned)")


@okd.command()
@click.option("--okd-version", default=None, help="Matrix row (default: matrix default_okd).")
def preflight(okd_version: str | None) -> None:
    """P0: read-only DNS / VIP / NTP / creds / BMC / disk gate.

    \b
    HARD gates (any failure aborts the build before anything is touched):
      - Full forward + PTR DNS for api, api-int, a *.apps probe, every
        node and both VIPs.
      - API & Ingress VIPs are FREE (no ARP/ping reply) and inside the
        machine network.
      - NTP host resolvable; age creds present; every BMC reachable;
        each node shows >=3 NVMe drives in its Redfish inventory and a
        ~256GB candidate M.2 (the rootDeviceHints target).
    """
    cfg = load_cluster_config(cluster=OKD_CLUSTER)
    o = cfg["okd"]
    base_domain = o["base_domain"]
    cname = o["cluster_name"]
    failures = 0

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal failures
        click.echo(f"  [{'PASS' if passed else 'FAIL'}] {label}{(' - ' + detail) if detail else ''}")
        if not passed:
            failures += 1

    click.echo(f"=== okd preflight ({OKD_CLUSTER}, OKD {okd_version or o.get('okd_version')}) ===")

    # --- DNS: forward + PTR (bare-metal OKD is unforgiving here) -------
    fqdn_api = f"api.{cname}.{base_domain}"
    fqdn_apiint = f"api-int.{cname}.{base_domain}"
    apps_probe = f"console-openshift-console.apps.{cname}.{base_domain}"
    api_vip, ingress_vip = o["api_vip"], o["ingress_vip"]

    check(f"DNS A {fqdn_api} → {api_vip}", dns_forward(fqdn_api) == api_vip, dns_forward(fqdn_api) or "no record")
    check(
        f"DNS A {fqdn_apiint} → {api_vip}",
        dns_forward(fqdn_apiint) == api_vip,
        dns_forward(fqdn_apiint) or "no record",
    )
    check(
        f"DNS A {apps_probe} → {ingress_vip}",
        dns_forward(apps_probe) == ingress_vip,
        dns_forward(apps_probe) or "no record",
    )
    check(f"PTR {api_vip}", dns_ptr(api_vip) is not None, dns_ptr(api_vip) or "no PTR")
    check(f"PTR {ingress_vip}", dns_ptr(ingress_vip) is not None, dns_ptr(ingress_vip) or "no PTR")

    for n in o["nodes"]:
        fwd = dns_forward(f"{n['name']}.{cname}.{base_domain}")
        check(f"DNS {n['name']} → {n['os_ip']}", fwd == n["os_ip"], fwd or "no record")
        check(f"PTR {n['os_ip']}", dns_ptr(n["os_ip"]) is not None, dns_ptr(n["os_ip"]) or "no PTR")

    # --- VIPs free + in machine network -------------------------------
    net = ipaddress.ip_network(o["machine_cidr"], strict=False)
    for label, vip in (("API", api_vip), ("Ingress", ingress_vip)):
        in_net = ipaddress.ip_address(vip) in net
        free = not ip_responds_to_ping(vip)
        check(f"{label} VIP {vip} in {net}", in_net)
        check(f"{label} VIP {vip} is FREE (no ping reply)", free)

    # --- NTP + creds --------------------------------------------------
    check(f"NTP host {o['ntp']} resolvable", dns_forward(o["ntp"]) is not None or ip_in(o["ntp"]))
    check("age creds present (DAPO_BMC_PASSWORD or REDFISH_*)", _have_bmc_creds())

    # --- per-node BMC + NVMe drive inventory --------------------------
    nodes = {n.hostname: n for n in load_nodes()}
    for entry in o["nodes"]:
        hn = next((h for h in OKD_NODE_HOSTNAMES if nodes.get(h) and nodes[h].os_hostname == entry["name"]), None)
        node = nodes.get(hn) if hn else None
        if node is None:
            check(f"{entry['name']} in nodes.json", False)
            continue
        try:
            client = _bmc_client(node)
            nvme = _redfish_nvme_drives(client)
            check(f"{entry['name']} BMC reachable", True, node.console_ip)
            check(
                f"{entry['name']} >=3 NVMe drives",
                len(nvme) >= 3,
                ", ".join(f"{d['model']}~{d['gb']}GB" for d in nvme) or "none seen",
            )
            check(
                f"{entry['name']} has a ~256GB M.2 candidate",
                any(150 <= d["gb"] <= 400 for d in nvme),
                "fill root_device_hint with this device's serial/wwn",
            )
        except SddcError as e:
            check(f"{entry['name']} BMC reachable", False, str(e))

    click.echo("")
    if failures:
        raise SddcError(f"{failures} preflight check(s) failed - fix before `sddc okd up`.")
    click.echo("All okd preflight checks passed.")


@okd.command(name="config-init")
@click.option("--api-vip", default=None, help="Override API VIP.")
@click.option("--ingress-vip", default=None, help="Override Ingress VIP.")
@click.option(
    "--etcd-placement",
    type=click.Choice(["optane-day2", "m2"]),
    default=None,
    help="optane-day2 (default): reserve Optane NS1, relocate via day-2 cmd. m2: etcd stays on M.2, full Optane to Ceph.",
)
def config_init(api_vip: str | None, ingress_vip: str | None, etcd_placement: str | None) -> None:
    """P1: idempotently merge the additive clusters.okd-lab block.

    \b
    Never clobbers a sibling cluster and never overwrites an existing
    okd-lab value (so a hand-edited VIP / root_device_hint survives a
    re-run). Also reports any missing OKD_* credential keys.
    """
    cfg_path = Path(DEFAULT_CONFIG_DIR) / "cluster-config.json"
    with open(cfg_path) as f:
        doc = json.load(f)
    clusters = doc.setdefault("clusters", {})

    block = _default_okd_block(None)
    if api_vip:
        block["okd"]["api_vip"] = api_vip
    if ingress_vip:
        block["okd"]["ingress_vip"] = ingress_vip
    if etcd_placement:
        block["okd"]["etcd_placement"] = etcd_placement

    existing = clusters.get(OKD_CLUSTER)
    if existing is None:
        clusters[OKD_CLUSTER] = block
        action = "created"
    else:
        _deep_merge_keep(existing, block)
        # Explicit CLI overrides DO win (the operator asked for it now).
        if api_vip:
            existing["okd"]["api_vip"] = api_vip
        if ingress_vip:
            existing["okd"]["ingress_vip"] = ingress_vip
        if etcd_placement:
            existing["okd"]["etcd_placement"] = etcd_placement
        action = "updated (missing keys filled)"

    cfg_path.write_text(json.dumps(doc, indent=2) + "\n")
    click.echo(f"clusters.{OKD_CLUSTER} {action} in {cfg_path}")

    o = clusters[OKD_CLUSTER]["okd"]
    click.echo(
        f"  API VIP {o['api_vip']} · Ingress VIP {o['ingress_vip']} · "
        f"MetalLB {o['metallb']['pool_start']}-{o['metallb']['pool_end']} · etcd={o['etcd_placement']}"
    )
    missing = [k for k in ("OKD_SSH_PUBKEY",) if not get_credential(k)]
    if missing:
        click.echo(f"  NOTE: missing creds {missing} - set with `sddc creds set` before `sddc okd gen-iso`.")
    unset_hints = [n["name"] for n in o["nodes"] if not n.get("root_device_hint")]
    if unset_hints:
        click.echo(
            f"  NOTE: root_device_hint unset for {unset_hints} - run `sddc okd preflight` to see each "
            "node's disks, then set the 256GB M.2 serial/wwn in cluster-config.json."
        )
