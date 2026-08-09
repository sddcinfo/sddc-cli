"""sddc k3s import-images - import container images into k3s containerd.

No docker daemon is used. All image operations go through k3s's bundled
containerd tooling (k3s ctr), which is always available after `sddc k3s install`;
locally-built images come from rootless buildah's containers storage.

Pipeline for each image:
  1. crictl check - skip if already in containerd
  2. [--from-buildah] Export from rootless buildah storage (for locally-built images)
  3. Try provisioning-server OCI tar (with SHA256 verify) when --provisioning-server is set
  4. Fall back to direct `k3s ctr images pull` from the public registry
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import click

from sddc.commands.k3s._core import (
    _crictl_image_exists,
    _fetch_oci_tar,
    _k3s_ctr_import,
    _k3s_ctr_import_path,
    _k3s_ctr_pull,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError

# Where `sddc gb10 serve up` stages OCI tarballs for the offline/air-gapped
# path. Auto-discovered when present and no --provisioning-server is given, so a
# direct-internet onboard still loads the local-only custom images (which have
# no registry behind them) instead of failing on a registry pull.
_DEFAULT_STAGE_DIR = Path("/data/provision/images")

# Images managed by this command (name:tag as they appear in containerd).
# Locally-built images are served as OCI tarballs by `sddc gb10 serve up`.
# Public images are pulled directly or pre-staged by the provisioning server.
_IMAGES = [
    "pyannote-diarize:latest",
    "scribe-tts:latest",
    "scribe-vllm-asr:latest",
    "docker.io/willfarrell/autoheal:latest",
    # autoswe stack
    "autoswe-journey-server:dev",
    # autosre dropbox sidecar (public image, pre-staged via docker pull;
    # offline appliance falls back to the docker-export path).
    "docker.io/filebrowser/filebrowser:v2.32.0",
    # repo-wiki static server (public image, pulled directly or pre-staged).
    "docker.io/library/nginx:1.27-alpine",
]

# Images that are built locally OR pre-staged in rootless buildah storage - both
# are candidates for `--from-buildah` (export from containers storage → import to
# containerd). Public images here (e.g. filebrowser) require an operator pull on a
# network-connected step before the offline cutover; thereafter
# `buildah push docker-archive | k3s ctr images import` works without the registry.
_LOCAL_BUILT_IMAGES = {
    "pyannote-diarize:latest",
    "scribe-tts:latest",
    "scribe-vllm-asr:latest",
    "autoswe-journey-server:dev",
    "docker.io/filebrowser/filebrowser:v2.32.0",
}

# The imagegen-photo flavor is a locally-built custom with no registry behind it
# and a content-addressed tag (localhost/imagegen-photo:src-<hash>): the tag
# changes exactly when the build context does. So an exact ref already in
# containerd is the same bytes (the top-of-loop crictl check skips it), and a
# rebuild produces a NEW tag that is absent and re-imports from buildah. Passed
# via --images, it joins the --from-buildah path here without being enumerated
# in _IMAGES, and is never chased down a doomed localhost registry pull.
_FORCE_BUILDAH_PREFIX = "localhost/imagegen-photo:"


def _is_force_buildah(image: str) -> bool:
    """A named local buildah image imported unconditionally on --from-buildah,
    even though it is not one of the enumerated _LOCAL_BUILT_IMAGES."""
    return image.startswith(_FORCE_BUILDAH_PREFIX)


def _image_tar_name(image: str) -> str:
    """Convert image:tag → safe filename for provisioning server lookup."""
    return image.replace("/", "_").replace(":", "_") + ".tar"


def _has_registry_host(image: str) -> bool:
    """True if the reference names a registry it could actually be pulled from.

    A bare ``scribe-tts:latest`` has no registry host, so ``k3s ctr images
    pull`` can never resolve it (containerd reads the ``:latest`` as a port and
    fails). Only refs whose first path component looks like a host
    (``docker.io``, ``ghcr.io:443``, ``localhost``) are pullable.
    """
    head = image.split("/", 1)[0] if "/" in image else ""
    return "." in head or ":" in head or head == "localhost"


def _buildah_image_exists(image: str) -> bool:
    """Return True if the image exists in rootless buildah's containers storage.

    Locally-built customs may be stored bare or `localhost/`-prefixed, so try both.
    """
    if shutil.which("buildah") is None:
        return False
    for ref in (image, f"localhost/{image}"):
        try:
            r = subprocess.run(
                ["buildah", "inspect", "--type", "image", ref],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if r.returncode == 0:
                return True
        except FileNotFoundError, subprocess.TimeoutExpired:
            return False
    return False


def _buildah_export_to_k3s(image: str) -> tuple[bool, str]:
    """Export image from rootless buildah storage and import it into k3s containerd.

    1. buildah push <image> docker-archive:<temp file>:<image>
    2. sudo k3s ctr images import <temp file>
    3. Remove temp file

    Returns (success, detail). NOTE: this offline appliance migration path has not
    been exercised on a real box in this change; validate on the next provisioning run.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix="k3s-import-"))
    tar_path = tmp_dir / _image_tar_name(image)
    try:
        save = subprocess.run(
            ["buildah", "push", image, f"docker-archive:{tar_path}:{image}"],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if save.returncode != 0:
            return False, f"buildah push to archive failed: {save.stderr[:200]}"

        ok, detail = _k3s_ctr_import_path(tar_path)
        return ok, detail
    except subprocess.TimeoutExpired:
        return False, "buildah push timed out after 600s"
    except Exception as e:
        return False, str(e)
    finally:
        tar_path.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


@k3s.command("import-images")
@click.option(
    "--images",
    multiple=True,
    help="Image(s) to import. Default: all production images.",
)
@click.option(
    "--provisioning-server",
    envvar="SDDC_PROVISIONING_SERVER",
    default=None,
    help="Base URL of provisioning server (e.g. https://10.88.0.1). "
    "When set, OCI tarballs are fetched from there rather than pulled from the registry.",
)
@click.option(
    "--from-buildah",
    "--from-docker",
    "from_buildah",
    is_flag=True,
    default=False,
    help="Export locally-built images from rootless buildah storage before trying "
    "the registry. Useful for migrating an existing local-build install to k3s. "
    "(--from-docker is a deprecated alias.)",
)
@click.option(
    "--images-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Directory of pre-staged OCI tarballs (offline path). Defaults to "
    f"{_DEFAULT_STAGE_DIR} when it exists. Loaded before any registry pull.",
)
def import_images(
    images: tuple[str, ...],
    provisioning_server: str | None,
    from_buildah: bool,
    images_dir: Path | None,
) -> None:
    """Import container images into k3s containerd.

    \b
    For each image (in order):
      1. Skip if already in containerd (crictl check)
      2. [--from-buildah] Export from rootless buildah storage (locally-built only)
      3. Fetch OCI tarball from --provisioning-server + verify SHA256 (when provided)
      4. Fall back to direct registry pull via k3s ctr images pull

    Uses k3s's bundled containerd tooling throughout.
    """
    targets = list(images) if images else _IMAGES
    if provisioning_server:
        provisioning_server = provisioning_server.rstrip("/")

    # Resolve the local staging dir: explicit flag wins, else the well-known
    # serve-staging location when it exists. This is the offline source for the
    # local-only custom images on a direct-internet onboard (no server URL).
    stage_dir = images_dir if images_dir is not None else (_DEFAULT_STAGE_DIR if _DEFAULT_STAGE_DIR.is_dir() else None)

    failed = 0
    for image in targets:
        if _crictl_image_exists(image):
            click.echo(f"[SKIP] {image} already in containerd")
            continue

        click.echo(f"[IMPORT] {image} ...")

        imported = False

        # 2. Try exporting from rootless buildah storage (locally-built images only)
        if from_buildah and not imported and (image in _LOCAL_BUILT_IMAGES or _is_force_buildah(image)):
            if _buildah_image_exists(image):
                click.echo(f"  Exporting from buildah: {image}")
                ok, detail = _buildah_export_to_k3s(image)
                if ok:
                    click.secho(f"  Imported from buildah: {detail}", fg="green")
                    imported = True
                else:
                    click.echo(f"  buildah export failed: {detail[:200]}")
            else:
                click.echo("  Not found in buildah storage - skipping --from-buildah path")

        # 3. Try provisioning server OCI tarball
        if provisioning_server and not imported:
            tar_name = _image_tar_name(image)
            tar_url = f"{provisioning_server}/images/{tar_name}"
            click.echo(f"  Fetching from provisioning server: {tar_url}")
            ok, data = _fetch_oci_tar(tar_url)
            if ok:
                ok2, detail = _k3s_ctr_import(data)
                if ok2:
                    click.secho(f"  Imported from provisioning server: {detail}", fg="green")
                    imported = True
                else:
                    click.echo(f"  k3s ctr import failed: {detail[:200]}")
            else:
                click.echo(f"  Provisioning server fetch failed: {data.decode()[:200]}")

        # 3b. Try a locally-staged OCI tarball (offline appliance; no server).
        # Streams from disk (these tars are 24-27 GB), and is the only source
        # for the local-only custom images that have no registry behind them.
        if stage_dir is not None and not imported:
            tar_path = stage_dir / _image_tar_name(image)
            if tar_path.exists():
                click.echo(f"  Importing staged OCI tar: {tar_path}")
                ok, detail = _k3s_ctr_import_path(tar_path)
                if ok:
                    click.secho(f"  Imported staged tar: {detail}", fg="green")
                    imported = True
                else:
                    click.echo(f"  Staged tar import failed: {detail[:200]}")

        # 4. Fall back to a direct registry pull - but ONLY for refs that name a
        # registry. A local-built custom (scribe-tts:latest, autoswe-journey-
        # server:dev) has NO registry behind it: its only sources are the
        # docker/provisioning-server/staged-tar paths above. Pulling it produced
        # a `dummy://scribe-tts:latest` parse error from containerd and
        # hard-failed the WHOLE `gb10 upgrade` on every published-release box
        # (which runs the ghcr image the chart names, not this local tag). Treat
        # an unsourced registry-less custom as a non-fatal skip instead.
        if not imported and (not _has_registry_host(image) or _is_force_buildah(image)):
            hint = (
                "build it and re-run with --from-buildah"
                if _is_force_buildah(image)
                else "deployed via its published chart image, or stage its OCI tar"
            )
            click.secho(
                f"  [SKIP] {image} not present and has no registry to pull from ({hint}).",
                fg="yellow",
            )
            continue
        if not imported:
            click.echo(f"  Pulling from registry: {image}")
            ok, detail = _k3s_ctr_pull(image)
            if ok:
                click.secho(f"  Pulled: {detail}", fg="green")
                imported = True
            else:
                click.secho(f"  FAILED: {detail[:200]}", fg="red")
                failed += 1

    if failed:
        raise SddcError(f"{failed} image(s) failed to import.")

    click.echo(f"\nImport complete: {len(targets) - failed}/{len(targets)} images loaded.")
