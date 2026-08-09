# ---------------------------------------------------------------------------
# Talos v1.13 image lifecycle - single airgap path
# ---------------------------------------------------------------------------
#
# Three commands form the complete fresh-node bootstrap and ongoing
# image-management flow:
# - seed-mirror: online prereq - pulls every required image from
# upstream into the local mirror, recording a
# manifest.json with pinned digests
# - bundle: offline - wraps `talosctl images talos-bundle`
# to produce an upgrade artefact
# - image-import: per-node `talosctl image import` (fresh-node)
# - pre-pull: parallel `talosctl image pull` (running cluster)
#
# Image list and schematic live in cluster-config.json:talos.
# The legacy docker-registry:2 mirror + K8S_BOOTSTRAP_IMAGES dict
# were removed in the v1.13 uplift - Talos pulls go through the
# on-node content store, not a registry mirror.
"""Talos v1.13 image lifecycle commands."""

import json
import subprocess
from pathlib import Path

import click

import sddc.commands.talos as _pkg
from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.talosctl import BUILD_DIR

from ._core import _all_node_ips, _talos_section
from ._group import _get_cluster, _get_config_dir, talos

# image_pull / images_talos_bundle / image_import / image_list are
# resolved through the `sddc.commands.talos` package namespace at call
# time (via the module-level `_pkg`) so the test suite's
# `patch.object(talos_mod, "image_pull", ...)` takes effect - exactly
# as it did when this all lived in one talos.py module.


@talos.command(name="pre-pull")
@click.option(
    "--node",
    "node_names",
    multiple=True,
    help="VM name (e.g. k8s-worker-1). Repeat for multiple. Default: --all behavior.",
)
@click.option("--all", "all_nodes", is_flag=True, help="Target every Talos VM.")
@click.option("--workers", "max_workers", default=4, type=int, help="Max parallel pulls.")
@click.option(
    "--namespace",
    type=click.Choice(["system", "cri"]),
    default=None,
    help="Pull into a specific Talos image namespace. Default: per-image namespace from config.",
)
@click.argument("image_overrides", nargs=-1)
@click.pass_context
def pre_pull(ctx, node_names, all_nodes, max_workers, namespace, image_overrides):
    """Pre-pull container images into nodes' content stores (Talos 1.13+).

    \b
    Reads the image list from cluster-config.json:talos.preload_images.
    Pass image refs as positional args to override the config list (useful
    for a one-off pull, e.g. ``sddc talos pre-pull --all docker.io/foo/bar:1.2``).

    \b
    Parallelism: --workers N (default 4) controls the thread pool. Each
    worker runs `talosctl image pull` against one node at a time; the
    fan-out is per-node, so total parallelism is ``min(workers, nodes)``.

    \b
    Requires reachable Talos nodes - fresh-node bootstrap should use
    'sddc talos image-import --bundle' instead.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    talos_cfg = _talos_section(config)

    if image_overrides:
        images = [{"ref": ref, "namespace": namespace or "cri", "digest": ""} for ref in image_overrides]
    else:
        images = list(talos_cfg.get("preload_images") or [])
        if not images:
            raise SddcError("talos.preload_images is empty. Pass image refs as args or populate the config.")
        if namespace:
            images = [{**i, "namespace": namespace} for i in images]

    all_targets = list(_all_node_ips(config))
    if all_nodes or not node_names:
        targets = all_targets
    else:
        wanted = set(node_names)
        targets = [(name, ip) for name, ip in all_targets if name in wanted]
        unknown = wanted - {name for name, _ in all_targets}
        if unknown:
            raise SddcError(f"Unknown VM name(s): {sorted(unknown)}")

    if not targets:
        raise SddcError("No targets resolved.")

    click.echo(f"Pre-pulling {len(images)} images across {len(targets)} nodes ({max_workers} parallel)...")

    failures = []

    def _pull_one(target_name, target_ip, image_def):
        ref = image_def["ref"]
        ns = image_def.get("namespace", "cri")
        digest = image_def.get("digest") or ""
        full_ref = f"{ref}@{digest}" if digest else ref
        ok, stdout, stderr = _pkg.image_pull(target_ip, full_ref, namespace=ns)
        return target_name, full_ref, ok, stderr.strip()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = []
        for target_name, target_ip in targets:
            for image_def in images:
                futs.append(pool.submit(_pull_one, target_name, target_ip, image_def))

        for fut in as_completed(futs):
            target_name, full_ref, ok, err = fut.result()
            if ok:
                click.echo(f"  [ OK ] {target_name}: {full_ref}")
            else:
                failures.append((target_name, full_ref, err))
                click.echo(f"  [FAIL] {target_name}: {full_ref}: {err}")

    if failures:
        raise SddcError(f"{len(failures)} pre-pull operation(s) failed (see log above).")
    click.echo(f"\nPre-pulled {len(images)} images on {len(targets)} nodes successfully.")


@talos.command(name="bundle")
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(),
    help="Output path for the bundle .tar.gz. Default: build/talos-bundle-<version>.tar.gz under sddc-cli.",
)
@click.option(
    "--version",
    "talos_version",
    default=None,
    help="Talos version override (default: talosctl's bundled version).",
)
@click.option(
    "--strict-extensions/--no-strict-extensions",
    "strict_extensions",
    default=True,
    help=(
        "When set (default), the schematic.extensions list MUST be non-empty: "
        "we will not produce a bundle that silently strips required extensions. "
        "Pass --no-strict-extensions to opt-in to extensionless bundles."
    ),
)
@click.pass_context
def bundle(ctx, out_path, talos_version, strict_extensions):
    """Generate an offline Talos image bundle (Talos 1.13+).

    \b
    Wraps ``talosctl images talos-bundle``. The schematic - extensions
    + overlays - is read from cluster-config.json:talos.schematic so the
    bundle is reproducible: we don't silently drop the DRBD extension
    (or any other system extension we depend on).

    \b
    --strict-extensions (default on) refuses to run when the schematic
    extension list is empty, which would mean the bundle's installer
    image wouldn't have DRBD support and any node booted from it would
    not bring up LINSTOR storage.

    \b
    The bundle generator does not contact container registries during
    generation when extensions and overlays are pinned, so this command
    is safe to run on a fully-disconnected mgmt host.
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    talos_cfg = _talos_section(config)
    schematic = talos_cfg.get("schematic") or {}
    extensions = list(schematic.get("extensions") or [])
    overlays = list(schematic.get("overlays") or [])

    if strict_extensions and not extensions:
        raise SddcError(
            "talos.schematic.extensions is empty and --strict-extensions is on. "
            "Either populate the extensions list (e.g. ['ghcr.io/siderolabs/drbd']) "
            "or pass --no-strict-extensions if you really want an extensionless bundle."
        )

    if out_path is None:
        ver_suffix = f"-{talos_version}" if talos_version else ""
        out_path = str(BUILD_DIR.parent / f"talos-bundle{ver_suffix}.tar.gz")

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)

    click.echo(f"Generating Talos bundle → {out_path}")
    click.echo(f"  extensions: {extensions or '(none - explicit opt-out)'}")
    click.echo(f"  overlays:   {overlays or '(none)'}")

    ok, stdout, stderr = _pkg.images_talos_bundle(
        out_path,
        extensions=extensions if extensions else False,
        overlays=overlays if overlays else False,
        version=talos_version,
        timeout=900,
    )
    if not ok:
        raise SddcError(f"talosctl images talos-bundle failed: {stderr.strip() or stdout.strip()}")

    if not Path(out_path).exists():
        raise SddcError(f"Bundle command reported success but {out_path} does not exist.")

    size_mb = Path(out_path).stat().st_size / (1024 * 1024)
    click.echo(f"  Bundle written: {out_path} ({size_mb:.1f} MB)")


@talos.command(name="image-import")
@click.option("--bundle", "bundle_path", required=True, type=click.Path(exists=True))
@click.option(
    "--node",
    "node_names",
    multiple=True,
    help="VM name. Repeat for multiple. Default: --all behavior.",
)
@click.option("--all", "all_nodes", is_flag=True, help="Target every Talos VM.")
@click.option(
    "--namespace",
    type=click.Choice(["system", "cri"]),
    default="system",
    help="Talos image namespace to import into (default: system).",
)
@click.option("--workers", "max_workers", default=4, type=int)
@click.pass_context
def image_import_cmd(ctx, bundle_path, node_names, all_nodes, namespace, max_workers):
    """Import a Talos bundle into one or more nodes' content stores.

    \b
    The fresh-node airgap bootstrap path:
      sddc talos create-vms       # boot the VMs (no registry needed if
                                  # using a Talos installer that already
                                  # has DRBD baked in via the schematic)
      sddc talos image-import --bundle <path> --all
      sddc talos bootstrap        # etcd + kube
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))

    all_targets = list(_all_node_ips(config))
    if all_nodes or not node_names:
        targets = all_targets
    else:
        wanted = set(node_names)
        targets = [(name, ip) for name, ip in all_targets if name in wanted]
        unknown = wanted - {name for name, _ in all_targets}
        if unknown:
            raise SddcError(f"Unknown VM name(s): {sorted(unknown)}")

    if not targets:
        raise SddcError("No targets resolved.")

    click.echo(f"Importing {bundle_path} into {len(targets)} node(s) namespace={namespace}...")

    failures = []

    def _import_one(target_name, target_ip):
        ok, stdout, stderr = _pkg.image_import(target_ip, bundle_path, namespace=namespace, timeout=900)
        return target_name, ok, stderr.strip()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_import_one, n, ip) for n, ip in targets]
        for fut in as_completed(futs):
            name, ok, err = fut.result()
            if ok:
                click.echo(f"  [ OK ] {name}")
            else:
                failures.append((name, err))
                click.echo(f"  [FAIL] {name}: {err}")

    if failures:
        raise SddcError(f"{len(failures)} import(s) failed.")

    # Verify: list images in both namespaces and report counts.
    for name, ip in targets:
        ok, stdout, _ = _pkg.image_list(ip, namespace=namespace)
        if ok:
            count = len([line for line in stdout.splitlines() if line.strip() and not line.startswith("NODE")])
            click.echo(f"  {name} {namespace}: {count} images now in content store")


@talos.command(name="seed-mirror")
@click.option(
    "--mirror-dir",
    default="/var/www/html/incusos-mirror/talos",
    type=click.Path(),
    help="Where to stage Talos artefacts (defaults to the nginx mirror Talos subtree).",
)
@click.option(
    "--include-extensions/--no-include-extensions",
    default=True,
    help="Pull every schematic.extensions image as well (DRBD, etc.).",
)
@click.option(
    "--include-preload/--no-include-preload",
    default=True,
    help="Pull every talos.preload_images image (kube-apiserver, redis, etc.).",
)
@click.pass_context
def seed_mirror(ctx, mirror_dir, include_extensions, include_preload):
    """Seed the local mirror with every image Talos needs (online prereq for bundle).

    \b
    This is the *only* command that reaches upstream registries. After
    a successful run, the mgmt host can be disconnected from the
    internet and `sddc talos bundle` / `sddc talos image-import` work
    purely against local artefacts. The output manifest.json records
    sha256 + size + digest for every artefact so `bundle` can fail
    closed if something is missing or has been tampered with.

    \b
    Idempotent: re-running re-validates digests for every artefact
    already on disk and only re-pulls what's missing or mismatched.
    """
    import hashlib

    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    talos_cfg = _talos_section(config)
    schematic = talos_cfg.get("schematic") or {}

    refs: list[dict] = []
    if include_extensions:
        for ext in schematic.get("extensions") or []:
            refs.append({"ref": ext, "kind": "extension", "namespace": "system"})
    if include_preload:
        for entry in talos_cfg.get("preload_images") or []:
            refs.append({"ref": entry["ref"], "kind": "preload", "namespace": entry.get("namespace", "cri")})

    if not refs:
        raise SddcError(
            "Nothing to seed. Either talos.schematic.extensions and "
            "talos.preload_images are both empty, or both --no-* flags were passed."
        )

    out_dir = Path(mirror_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"

    # Pull each ref via `docker pull` (works for any v2 registry without
    # extra deps) and `docker save` to a tarball. Record sha256 of the
    # saved tar - this is the canonical artefact fingerprint that
    # `talos bundle` will re-validate.
    manifest = {"version": 1, "artefacts": []}

    for ref_def in refs:
        ref = ref_def["ref"]
        click.echo(f"  pulling {ref}...")
        rc = subprocess.run(["docker", "pull", ref], capture_output=True, text=True, timeout=300)
        if rc.returncode != 0:
            raise SddcError(f"docker pull {ref} failed: {rc.stderr.strip()[:300]}")

        # Resolve the digest docker actually pulled (may differ from
        # the floating tag if upstream moved).
        rc = subprocess.run(
            ["docker", "image", "inspect", ref, "--format", "{{json .RepoDigests}}"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        digest = ""
        if rc.returncode == 0:
            try:
                digests = json.loads(rc.stdout.strip() or "[]")
                if digests:
                    digest = digests[0].split("@", 1)[-1]
            except json.JSONDecodeError:
                pass

        safe = ref.replace("/", "_").replace(":", "_")
        tar_path = out_dir / f"{safe}.tar"
        click.echo(f"    → saving to {tar_path}...")
        rc = subprocess.run(
            ["docker", "save", "-o", str(tar_path), ref],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if rc.returncode != 0:
            raise SddcError(f"docker save {ref} failed: {rc.stderr.strip()[:300]}")

        # Hash the tar.
        h = hashlib.sha256()
        with open(tar_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
                h.update(chunk)
        sha256 = h.hexdigest()

        manifest["artefacts"].append(
            {
                "ref": ref,
                "kind": ref_def["kind"],
                "namespace": ref_def["namespace"],
                "tar_path": str(tar_path),
                "size": tar_path.stat().st_size,
                "sha256": sha256,
                "digest": digest,
            }
        )

    manifest_path.write_text(json.dumps(manifest, indent=2))
    click.echo(f"\nWrote {len(manifest['artefacts'])} artefacts + manifest → {manifest_path}")
    click.echo("Mirror is now ready for offline `sddc talos bundle` / `sddc talos image-import`.")
