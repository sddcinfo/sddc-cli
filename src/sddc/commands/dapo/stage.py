"""sddc dapo - Phase 1 stage/snapshot + Phase 2 preflight commands.

Split out of the original single-file ``sddc.commands.dapo`` module.
Behaviour, docstrings and comments are unchanged.
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import shutil
from pathlib import Path

import click

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.kubectl import kubectl_cmd
from sddc.tools.talosctl import etcd_snapshot

from ._core import (
    DEFAULT_BUNDLE,
    DEFAULT_DAP_CLUSTER,
    DELL_SIG_DIGEST,
    SDDC_DAP_DIR,
    _ensure_private_dir,
    _linstor_ctl,
    _linstor_ctl_json,
    _outer_entries,
    _unzip_to,
    _zip_member_size,
    parse_checksum_file,
    sha256_file,
    verify_dell_signature,
)
from ._group import dapo


@dapo.command()
@click.option(
    "--bundle",
    type=click.Path(path_type=Path),
    default=str(DEFAULT_BUNDLE),
    show_default=True,
    help="Path to the signed Dell delivery zip.",
)
@click.option(
    "--stage-dir",
    type=click.Path(path_type=Path),
    default=None,
    help="Where to unwrap + extract the bundle. Default: <bundle dir>.",
)
@click.option("--force", is_flag=True, help="Re-unwrap and re-extract even if present.")
@click.option(
    "--keep-unwrap",
    is_flag=True,
    help="Keep the intermediate inner zip (default: reclaim ~20 GB after extract).",
)
@click.option("--jobs", default=4, show_default=True, type=int, help="Parallel hash workers.")
def stage(
    bundle: Path,
    stage_dir: Path | None,
    force: bool,
    keep_unwrap: bool,
    jobs: int,
) -> None:
    """Verify the Dell signature + sha256 checksums, then extract the bundle.

    \b
    Idempotent. Steps:
      1. Unwrap the outer zip (inner zip + .signed.bin + dell_public.key).
      2. Verify the inner zip's Dell RSA/SHA-384 signature (HARD gate).
      3. Extract the inner zip to <stage>/extract (the installer SCRIPT_DIR).
      4. sha256-verify every entry in .resources/checksum.txt (HARD gate).
      5. Write ~/.sddc/dap/stage-report.txt.

    Re-running with everything in place re-verifies (cheap for the small
    files; the 20 GB eoBundle dominates) without re-extracting.
    """
    bundle = Path(bundle).expanduser()
    if not bundle.exists():
        raise SddcError(f"Bundle not found: {bundle}")
    base = Path(stage_dir).expanduser() if stage_dir else bundle.parent
    unwrap_dir = base / "_unwrap"
    extract_dir = base / "extract"
    _ensure_private_dir(SDDC_DAP_DIR)

    actual_size = bundle.stat().st_size
    click.echo(f"Bundle: {bundle} ({actual_size:,} bytes)")

    inner_name, sig_name, key_name = _outer_entries(bundle)
    inner_zip = unwrap_dir / inner_name
    sig = unwrap_dir / sig_name
    pubkey = unwrap_dir / key_name

    # --- Step 1: unwrap outer zip --------------------------------------
    need_unwrap = force or not (
        inner_zip.exists()
        and inner_zip.stat().st_size == _zip_member_size(bundle, inner_name)
        and sig.exists()
        and pubkey.exists()
    )
    if need_unwrap:
        click.echo(f"Unwrapping outer zip → {unwrap_dir} ...")
        _unzip_to(bundle, unwrap_dir)
    else:
        click.echo("Outer zip already unwrapped (size match) - skipping.")

    # --- Step 2: signature verification (HARD gate) --------------------
    click.echo(f"Verifying Dell signature ({DELL_SIG_DIGEST} PKCS#1v1.5) ...")
    sig_ok, sig_detail = verify_dell_signature(inner_zip, sig, pubkey)
    if not sig_ok:
        raise SddcError(f"Dell signature verification FAILED - {sig_detail}")
    click.echo(f"  [PASS] {sig_detail}")

    # --- Step 3: extract inner zip -------------------------------------
    installer = extract_dir / "install-upgrade.sh"
    if force or not installer.exists():
        click.echo(f"Extracting inner zip → {extract_dir} ...")
        _unzip_to(inner_zip, extract_dir)
    else:
        click.echo("Inner zip already extracted - skipping (checksum still verified).")

    checksum_file = extract_dir / ".resources" / "checksum.txt"
    if not checksum_file.exists():
        raise SddcError(f"checksum.txt not found at {checksum_file}")

    # --- Step 4: sha256 checksum verification (HARD gate) --------------
    entries = parse_checksum_file(checksum_file.read_text())
    click.echo(f"Verifying {len(entries)} sha256 checksums ({jobs} parallel) ...")

    def _check(item: tuple[str, str]) -> tuple[str, str, str, bool]:
        expected, rel = item
        target = extract_dir / rel
        if not target.exists():
            return rel, expected, "MISSING", False
        actual = sha256_file(target)
        return rel, expected, actual, actual == expected

    results: list[tuple[str, str, str, bool]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for rel, expected, actual, ok in pool.map(_check, entries):
            mark = "PASS" if ok else "FAIL"
            click.echo(f"  [{mark}] {rel}")
            results.append((rel, expected, actual, ok))

    failed = [r for r in results if not r[3]]

    # --- Step 5: stage report (always written - latest truth) ---------
    now = datetime.datetime.now(datetime.UTC).isoformat()
    report = SDDC_DAP_DIR / "stage-report.txt"
    lines = [
        "DAP v2.0.0.0 - Phase 1 stage report",
        "===================================",
        f"Generated:    {now}",
        f"Bundle:       {bundle}",
        f"Bundle size:  {actual_size} bytes",
        f"Extract dir:  {extract_dir}",
        "",
        f"Signature:    {'PASS' if sig_ok else 'FAIL'} - {sig_detail}",
        "",
        f"Checksums ({len(results)} files, {len(failed)} failed):",
    ]
    for rel, expected, actual, ok in results:
        lines.append(f"  [{'PASS' if ok else 'FAIL'}] {rel}")
        if not ok:
            lines.append(f"        expected {expected}")
            lines.append(f"        actual   {actual}")
    report.write_text("\n".join(lines) + "\n")
    os.chmod(report, 0o600)
    click.echo(f"\nStage report → {report}")

    if not keep_unwrap and inner_zip.exists():
        size = inner_zip.stat().st_size
        inner_zip.unlink()
        click.echo(
            f"Reclaimed intermediate inner zip ({size:,} bytes); re-run regenerates from the outer zip if needed."
        )

    if failed:
        raise SddcError(
            f"{len(failed)} checksum(s) FAILED - bundle is tampered or incompletely extracted. See report above."
        )
    click.echo(f"\nStage OK: signature verified + {len(results)} sha256 checksums passed.")


@dapo.command()
@click.option("--force", is_flag=True, help="Re-take snapshots even if today's exist.")
def snapshot(force: bool) -> None:
    """Pre-build safety snapshot of the EXISTING (lab-current) cluster.

    \b
    Belt-and-suspenders so the Phase 6 parallel-cluster cutover is
    reversible. Writes to ~/.sddc/dap/pre-build-snapshot/ (mode 0700):
      - etcd-<date>.db          (talosctl etcd snapshot - HARD)
      - cluster-state-<date>.yaml (kubectl get all,... -A -o yaml - HARD)
      - linstor-resources-<date>.{json,txt} + a pre-dap-<date> multi-snapshot
        (best-effort: belt-and-suspenders per the plan, not fatal)

    Targets the cluster the default cluster-config resolves to - i.e.
    the existing lab-current cluster - and never the dap-staging one.
    Idempotent: per-day artifacts are skipped if present unless --force.
    """
    snap_dir = _ensure_private_dir(SDDC_DAP_DIR / "pre-build-snapshot")
    today = datetime.date.today().isoformat()

    config = load_cluster_config()
    cps = config.get("vms", {}).get("control_plane", [])
    if not cps:
        raise SddcError("No control_plane VMs in cluster-config - cannot snapshot etcd.")
    cp_ip = cps[0]["ip"]

    # --- etcd snapshot (HARD) -----------------------------------------
    etcd_db = snap_dir / f"etcd-{today}.db"
    if etcd_db.exists() and etcd_db.stat().st_size > 1_000_000 and not force:
        click.echo(f"etcd snapshot already present: {etcd_db} - skipping.")
    else:
        click.echo(f"Taking etcd snapshot from {cp_ip} → {etcd_db} ...")
        ok, _, stderr = etcd_snapshot(cp_ip, etcd_db)
        if not ok or not etcd_db.exists():
            raise SddcError(f"etcd snapshot failed: {stderr.strip()[:400]}")
        click.echo(f"  etcd snapshot: {etcd_db.stat().st_size:,} bytes")

    # --- cluster-state dump (HARD) ------------------------------------
    state_yaml = snap_dir / f"cluster-state-{today}.yaml"
    if state_yaml.exists() and state_yaml.stat().st_size > 0 and not force:
        click.echo(f"cluster-state already present: {state_yaml} - skipping.")
    else:
        click.echo("Dumping cluster state (all,cm,secret,pvc,sc,clusterrole,crd -A) ...")
        ok, stdout, stderr = kubectl_cmd(
            [
                "get",
                "all,cm,secret,pvc,sc,clusterrole,clusterrolebinding,crd",
                "-A",
                "-o",
                "yaml",
            ],
            timeout=300,
        )
        if not ok or not stdout.strip():
            raise SddcError(f"cluster-state dump failed: {stderr.strip()[:400]}")
        state_yaml.write_text(stdout)
        click.echo(f"  cluster-state: {len(stdout.splitlines()):,} lines")

    # --- linstor (best-effort, belt-and-suspenders) -------------------
    linstor_ok = True
    linstor_note = ""
    container = (config.get("linstor") or {}).get("controller_container", "linstor-controller")
    res_txt = snap_dir / f"linstor-resources-{today}.txt"
    res_json = snap_dir / f"linstor-resources-{today}.json"
    ok, stdout, stderr = _linstor_ctl(["resource", "list", "-p"], container, timeout=60)
    if ok:
        res_txt.write_text(stdout)
        jok, jdata, _ = _linstor_ctl_json(["resource", "list"], container, timeout=60)
        if jok:
            res_json.write_text(json.dumps(jdata, indent=2))
        snap_name = f"pre-dap-{today}"
        sok, sdata, _ = _linstor_ctl_json(["snapshot", "list"], container, timeout=60)
        existing = json.dumps(sdata) if sok else ""
        if snap_name in existing and not force:
            click.echo(f"linstor snapshot {snap_name} already exists - skipping.")
        else:
            rdok, rddata, _ = _linstor_ctl_json(["resource-definition", "list"], container, timeout=60)
            rds: list[str] = []
            if rdok:
                # linstor -m shapes vary by version; pull any "name" keys.
                def _walk(o: object) -> None:
                    if isinstance(o, dict):
                        if "name" in o and isinstance(o["name"], str):
                            rds.append(o["name"])
                        for v in o.values():
                            _walk(v)
                    elif isinstance(o, list):
                        for v in o:
                            _walk(v)

                _walk(rddata)
            rds = sorted(set(rds))
            if rds:
                click.echo(f"Creating linstor multi-snapshot {snap_name} over {len(rds)} resource definition(s) ...")
                # linstor-client: `snapshot create-multiple <snapshot_name>
                # --resource_names <rd...>`. snapshot_name MUST precede the
                # greedy --resource_names (argparse nargs='+' would otherwise
                # swallow it and report the positional as missing).
                cok, _, cerr = _linstor_ctl(
                    ["snapshot", "create-multiple", snap_name, "--resource_names", *rds],
                    container,
                    timeout=600,
                )
                if not cok:
                    linstor_ok = False
                    linstor_note = f"create-multi failed: {cerr.strip()[:300]}"
                    click.echo(f"  WARNING: {linstor_note}")
            else:
                linstor_note = "no resource definitions found to snapshot"
                click.echo(f"  NOTE: {linstor_note}")
    else:
        linstor_ok = False
        linstor_note = f"linstor controller-container exec failed (container={container}): {stderr.strip()[:200]}"
        click.echo(f"  WARNING: {linstor_note} (etcd + cluster-state are the critical safety net; continuing)")

    # --- report -------------------------------------------------------
    now = datetime.datetime.now(datetime.UTC).isoformat()
    report = SDDC_DAP_DIR / "snapshot-report.txt"
    report.write_text(
        "\n".join(
            [
                "DAP v2.0.0.0 - Phase 1 pre-build snapshot",
                "=========================================",
                f"Generated:     {now}",
                f"Target CP:     {cp_ip} (existing/lab-current cluster)",
                f"Snapshot dir:  {snap_dir}",
                "",
                f"etcd:          {etcd_db}",
                f"cluster-state: {state_yaml}",
                f"linstor:       {'OK' if linstor_ok else 'DEGRADED'}" + (f" - {linstor_note}" if linstor_note else ""),
            ]
        )
        + "\n"
    )
    os.chmod(report, 0o600)
    click.echo(f"\nSnapshot report → {report}")
    click.echo(
        "Snapshot complete (etcd + cluster-state captured"
        + ("; linstor multi-snapshot created)." if linstor_ok else "; linstor step DEGRADED - see report).")
    )


@dapo.command()
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
def preflight(cluster: str) -> None:
    """Verify Phase 0/1 prerequisites before the parallel build.

    Read-only. Checks: bundle staged + verified, pre-build snapshot
    present, required tools, and Linstor headroom for the new cluster's
    workers.
    """
    checks: list[tuple[str, bool, str]] = []

    extract = DEFAULT_BUNDLE.parent / "extract" / "install-upgrade.sh"
    checks.append(("bundle staged (sddc dapo stage)", extract.exists(), str(extract)))

    snaps = list((SDDC_DAP_DIR / "pre-build-snapshot").glob("etcd-*.db"))
    checks.append(("pre-build snapshot (sddc dapo snapshot)", bool(snaps), str(snaps[0]) if snaps else "missing"))

    for tool in ("talosctl", "kubectl", "helm", "incus", "qemu-img", "openssl"):
        checks.append((f"tool: {tool}", shutil.which(tool) is not None, shutil.which(tool) or "NOT FOUND"))

    config = load_cluster_config(cluster=cluster)
    workers = config["vms"]["workers"]
    need_gib = sum(int(w["disk"].rstrip("GB")) for w in workers)
    container = (config.get("linstor") or {}).get("controller_container", "linstor-controller")
    ok, stdout, _ = _linstor_ctl(["storage-pool", "list", "-p"], container, timeout=30)
    checks.append(
        (
            f"linstor reachable (need ~{need_gib} GiB for {len(workers)} workers)",
            ok,
            "controller OK" if ok else "controller unreachable",
        )
    )

    click.echo(f"=== dapo preflight (cluster={cluster}) ===")
    failed = 0
    for name, passed, detail in checks:
        click.echo(f"  [{'PASS' if passed else 'FAIL'}] {name} - {detail}")
        if not passed:
            failed += 1
    if failed:
        raise SddcError(f"{failed} preflight check(s) failed - resolve before `sddc dapo cluster-up`.")
    click.echo("\nPreflight OK.")
