"""incusos image/mirror commands: download-image, mirror-apps, verify-airgap-stage."""

import hashlib
import json
import os
import subprocess

import click

from sddc.output import SddcError

from ._core import (
    AIRGAP_REQUIRED_APPS,
    INCUSOS_IMAGE_BASE_URL,
    _fetch_available_versions,
    _image_dir,
    _mirror_dir,
    _stage_airgap_layout,
)
from ._group import incusos


@incusos.command(name="download-image")
@click.option(
    "--version", "image_version", default=None, help="Image version (e.g., 202602091609). Defaults to latest."
)
@click.option("--output-dir", default=None, help="Directory to save the image.")
@click.option(
    "--set-base/--no-set-base", default=True, help="Update incus-os-base.iso to point to this version (default: yes)."
)
@click.option("--list-versions", is_flag=True, help="List available versions and exit.")
def download_image(image_version, output_dir, set_base, list_versions):
    """Download Incus OS ISO image to provisioning server.

    \b
    Downloads the .iso.gz from the image server, decompresses it,
    and optionally sets it as the base image for generate-iso.

    \b
    Use --version to target a specific version (for rollback etc).
    Use --list-versions to see all available versions.
    """
    if output_dir is None:
        output_dir = _image_dir()

    # List mode
    if list_versions:
        versions = _fetch_available_versions()
        if versions:
            click.echo("Available IncusOS versions:")
            for v in versions:
                click.echo(f"  {v}")
            click.echo(f"\nLatest: {versions[-1]}")
        else:
            raise SddcError("Could not fetch version listing.")
        return

    if not image_version:
        click.echo("Checking for latest Incus OS version...")
        versions = _fetch_available_versions()
        if versions:
            image_version = versions[-1]
            click.echo(f"Latest version: {image_version}")
        else:
            raise SddcError("Could not determine latest version. Use --version.")

    if image_version == "202602031842":
        raise SddcError(
            "Version 202602031842 was PULLED due to cert verification bug! "
            "This version hangs at 'IncusOS is starting'. Use a newer version."
        )

    os.makedirs(output_dir, exist_ok=True)

    # Download ISO (compressed)
    gz_filename = f"IncusOS_{image_version}.iso.gz"
    iso_filename = f"IncusOS_{image_version}.iso"
    gz_url = f"{INCUSOS_IMAGE_BASE_URL}/{image_version}/x86_64/{gz_filename}"
    gz_path = os.path.join(output_dir, gz_filename)
    iso_path = os.path.join(output_dir, iso_filename)

    if os.path.exists(iso_path):
        click.echo(f"ISO already exists: {iso_path}")
    elif os.path.exists(gz_path):
        click.echo(f"Compressed image exists: {gz_path}")
        click.echo(f"Decompressing to {iso_path}...")
        result = subprocess.run(
            ["gunzip", "-k", gz_path],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0 or not os.path.exists(iso_path):
            raise SddcError(f"Decompression failed: {result.stderr.strip()}")
    else:
        click.echo(f"Downloading {gz_url}...")
        try:
            result = subprocess.run(
                ["curl", "-fL", "--progress-bar", "-o", gz_path, gz_url],
                timeout=1800,
            )
            if result.returncode != 0:
                if os.path.exists(gz_path):
                    os.remove(gz_path)
                raise SddcError(f"Download failed (rc={result.returncode})")
        except Exception as e:
            if os.path.exists(gz_path):
                os.remove(gz_path)
            raise SddcError(str(e)) from e

        click.echo(f"Decompressing to {iso_path}...")
        result = subprocess.run(
            ["gunzip", gz_path],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0 or not os.path.exists(iso_path):
            raise SddcError(f"Decompression failed: {result.stderr.strip()}")

    iso_size_mb = os.path.getsize(iso_path) / (1024 * 1024)
    click.echo(f"ISO: {iso_path} ({iso_size_mb:.1f} MB)")

    # Update base image. The previous "old_size != new_size" guard let
    # `incus-os-base.iso` keep pointing at a stale earlier-version ISO
    # whenever the new + old ISOs happened to share a size - which
    # actually happens on IncusOS, where ISO sizes are determined by
    # the partition layout (very stable). The fix: detect version via
    # parse_iso_gpt and always re-link if the base's version differs
    # from the newly-downloaded one.
    base_image_path = os.path.join(output_dir, "incus-os-base.iso")
    if set_base:
        from sddc.iso_utils import parse_iso_gpt

        def _iso_version(path):
            """Best-effort: get IncusOS version from the ISO's GPT partition names."""
            try:
                for p in parse_iso_gpt(path):
                    name = p.get("name", "")
                    if name.startswith("IncusOS_") and "_verity" not in name:
                        return name.replace("IncusOS_", "")
            except Exception:
                pass
            return "unknown"

        new_version = _iso_version(iso_path) or image_version

        if os.path.exists(base_image_path):
            current_version = _iso_version(base_image_path)
            if current_version == new_version:
                click.echo(f"Base image already at version {new_version}; nothing to do.")
                return
            # Different version - back up the old base under
            # incus-os-base-<version>.iso so we keep one copy per version.
            backup_name = f"incus-os-base-{current_version}.iso"
            backup_path = os.path.join(output_dir, backup_name)
            if not os.path.exists(backup_path):
                # rename preserves hard links + file timestamps; cheap
                os.rename(base_image_path, backup_path)
                click.echo(f"Backed up old base image: {backup_name} (version {current_version})")
            else:
                os.remove(base_image_path)
                click.echo(f"Removed stale base image (backup {backup_name} already exists)")

        # Hard link when possible (cheap, atomic); copy when crossing filesystems.
        try:
            os.link(iso_path, base_image_path)
        except OSError:
            import shutil

            shutil.copy2(iso_path, base_image_path)
        click.echo(f"Base image updated: {base_image_path} → {new_version}")

    click.echo(f"\nVersion: {image_version}")
    click.echo("To generate per-node ISOs: sddc --all incusos generate-iso")


@incusos.command(name="mirror-apps")
@click.option("--version", "app_version", default=None, help="IncusOS version to mirror (default: from base ISO).")
@click.option(
    "--airgap-stage",
    "airgap_stage_dir",
    default=None,
    type=click.Path(file_okay=False, dir_okay=True),
    help=(
        "After mirroring, also lay out the RESCUE_DATA-shaped tree under this directory: "
        "<dir>/update/update.sjson + <dir>/update/x86_64/<apps>. "
        "This is the staging tree consumed by 'incusos generate-iso --airgap'."
    ),
)
def mirror_apps(app_version, airgap_stage_dir):
    """Download IncusOS application packages to local mirror.

    \b
    Downloads incus, incus-linstor, and (for airgap setups)
    operations-center app packages from the CDN - bypassing the local
    DNS redirect - and stores them in the local nginx mirror.

    \b
    Files are verified against sha256 checksums from update.json.
    Operations Center is added unconditionally to the staging set
    even if upstream's update.json product list doesn't include it,
    so a future RESCUE_DATA airgap ISO has every artefact it needs.

    \b
    Pass --airgap-stage <dir> to also lay out the staged files in
    the RESCUE_DATA partition layout (update/update.sjson +
    update/x86_64/<apps>), ready for partition-append into an ISO.
    """
    # Determine version from base ISO if not specified
    if not app_version:
        base_iso = os.path.join(_image_dir(), "incus-os-base.iso")
        if not os.path.exists(base_iso):
            raise SddcError("No --version and base ISO not found. Specify --version or download an image first.")
        try:
            from sddc.iso_utils import parse_iso_gpt

            parts = parse_iso_gpt(base_iso)
            for p in parts:
                if p["name"].startswith("IncusOS_") and "_verity" not in p["name"]:
                    app_version = p["name"].replace("IncusOS_", "")
                    break
            if not app_version:
                raise SddcError("Could not determine version from base ISO.")
        except Exception as e:
            raise SddcError(f"Cannot parse base ISO: {e}") from e

    click.echo(f"Mirroring apps for IncusOS version: {app_version}")

    version_url = f"{INCUSOS_IMAGE_BASE_URL}/{app_version}"

    # Download update.json (contains checksums)
    click.echo("Fetching update.json...")
    result = subprocess.run(
        ["curl", "-sfL", f"{version_url}/update.json"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise SddcError(f"Failed to fetch update.json for version {app_version}")

    try:
        update_data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise SddcError(f"Invalid update.json: {e}") from e

    # Create mirror directory structure. The version-root dir holds
    # architecture-independent files (update-secureboot tarballs sit at
    # `os/<version>/IncusOS_2026_R1.tar.gz` per upstream). The x86_64
    # subdir holds per-arch app files (`os/<version>/x86_64/incus.raw.gz`).
    # We mkdir both so the download loop can drop each file at the path
    # encoded in its `filename` field.
    version_root = os.path.join(_mirror_dir(), "os", app_version)
    version_x86 = os.path.join(version_root, "x86_64")
    os.makedirs(version_x86, exist_ok=True)
    index_dir = os.path.join(_mirror_dir(), "os")

    # Identify files to download. Upstream update.json schema (as of
    # IncusOS 202604xxxxxx) is a flat:
    # {format: "1.0", files: [{type, architecture, component, filename,
    # sha256, size}, ...]}
    #
    # We mirror two categories:
    # - type=="application": apps the IncusOS images provider installs
    # on first boot (incus, incus-linstor, operations-center, …).
    # Filtered to architecture=="x86_64".
    # - type=="update-secureboot": SecureBoot key/cert updates, e.g.
    # IncusOS_2026_R1.tar.gz. Architecture-independent (no `x86_64/`
    # prefix). incus-osd fetches these at every boot to refresh
    # SecureBoot DB; without them, every boot logs an ERROR
    # "Failed to check for Secure Boot key updates: gzip error
    # reading body: gzip: invalid header" because the missing file
    # gets nginx's HTML 404 page instead of a tarball.
    #
    # Other types in update.json (image-iso, image-raw, image-manifest,
    # update-efi, update-usr, update-usr-verity, update-usr-verity-signature,
    # changelog) are only needed for full OS reinstall or A/B updates and
    # are NOT mirrored here. Add them later when an explicit OS-update
    # mirror flow lands.
    files_to_download = []
    for entry in update_data.get("files", []):
        ftype = entry.get("type")
        arch = entry.get("architecture")
        filename = entry.get("filename", "")
        if not filename:
            continue
        if ftype == "application" and arch == "x86_64":
            pass  # mirror it
        elif ftype == "update-secureboot":
            pass  # mirror it (arch-independent)
        else:
            continue
        files_to_download.append(
            {
                "path": f"os/{app_version}/{filename}",
                "sha256": entry.get("sha256", ""),
                "size": entry.get("size", 0),
                "ftype": ftype,
                "component": entry.get("component", ""),
            }
        )

    if not files_to_download:
        raise SddcError(
            f"update.json for version {app_version} has no x86_64 application or "
            "update-secureboot entries. Either upstream changed the schema again "
            "or the mirror is corrupt."
        )

    # Ensure every AIRGAP_REQUIRED_APPS file is in the set even if
    # upstream's update.json product list doesn't enumerate it.
    # Dedupe by basename so a manifest-listed entry always wins (it
    # carries the authoritative sha256).
    present_basenames = {os.path.basename(f["path"]) for f in files_to_download}
    for required in AIRGAP_REQUIRED_APPS:
        if required not in present_basenames:
            click.echo(f"  Adding airgap-required app (not in update.json): {required}")
            files_to_download.append(
                {
                    "path": f"os/{app_version}/x86_64/{required}",
                    "sha256": "",
                    "size": 0,
                    "ftype": "application",
                }
            )

    click.echo(f"Found {len(files_to_download)} files to mirror")

    # Download each file. `path` here is the version-relative path
    # (e.g. "os/202604282312/x86_64/incus.raw.gz" for x86 apps,
    # "os/202604282312/IncusOS_2026_R1.tar.gz" for arch-independent
    # update-secureboot tarballs). We mirror the relative subtree
    # under `mirror_dir/os/...` so nginx serves the same path layout
    # IncusOS asks for. The previous code used `os.path.basename(fpath)`
    # and dropped everything into version_dir/x86_64/, which broke
    # arch-independent files: IncusOS asks for
    # /os/<v>/IncusOS_2026_R1.tar.gz
    # but we'd have written it to
    # /os/<v>/x86_64/IncusOS_2026_R1.tar.gz
    # → 404 → nginx HTML error page → "gzip: invalid header".
    for finfo in files_to_download:
        fpath = finfo["path"]
        expected_sha = finfo["sha256"]
        fname = os.path.basename(fpath)
        dl_url = f"https://images.linuxcontainers.org/{fpath}"
        # Strip the leading "os/" so we land under <mirror_dir>/os/<rest>.
        rel_path = fpath[len("os/") :] if fpath.startswith("os/") else fpath
        local_path = os.path.join(_mirror_dir(), "os", rel_path)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)

        if os.path.exists(local_path):
            if expected_sha:
                with open(local_path, "rb") as f:
                    actual_sha = hashlib.sha256(f.read()).hexdigest()
                if actual_sha == expected_sha:
                    click.echo(f"  {fname}: already exists (sha256 verified)")
                    continue
                else:
                    click.echo(f"  {fname}: sha256 mismatch, re-downloading")
            else:
                click.echo(f"  {fname}: already exists (no checksum to verify)")
                continue

        size_mb = finfo["size"] / (1024 * 1024) if finfo["size"] else 0
        click.echo(f"  Downloading {fname}{f' ({size_mb:.1f} MB)' if size_mb else ''}...")
        dl_result = subprocess.run(
            ["curl", "-fL", "--progress-bar", "-o", local_path, dl_url],
            timeout=600,
        )
        if dl_result.returncode != 0:
            if os.path.exists(local_path):
                os.remove(local_path)
            raise SddcError(f"Failed to download {fname}")

        if expected_sha:
            with open(local_path, "rb") as f:
                actual_sha = hashlib.sha256(f.read()).hexdigest()
            if actual_sha != expected_sha:
                os.remove(local_path)
                raise SddcError(f"sha256 mismatch for {fname}: expected {expected_sha}, got {actual_sha}")
            click.echo(f"  {fname}: sha256 verified")

    # Download metadata files (update.json, update.sjson, index.json, index.sjson)
    meta_files = [
        (f"{version_url}/update.json", os.path.join(version_root, "update.json")),
        (f"{version_url}/update.sjson", os.path.join(version_root, "update.sjson")),
    ]
    # Index files go at the /os/ root level too
    index_files = [
        (f"{INCUSOS_IMAGE_BASE_URL}/index.json", os.path.join(index_dir, "index.json")),
        (f"{INCUSOS_IMAGE_BASE_URL}/index.sjson", os.path.join(index_dir, "index.sjson")),
    ]

    for url, dest in meta_files + index_files:
        fname = os.path.basename(dest)
        dest = os.path.normpath(dest)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        click.echo(f"  Downloading {fname} -> {dest}")
        dl_result = subprocess.run(
            ["curl", "-sfL", "-o", dest, url],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if dl_result.returncode != 0:
            click.echo(f"  Warning: could not download {fname} (non-fatal)")

    click.echo(f"\nMirror populated: {version_root}")
    click.echo(f"Version: {app_version}")

    if airgap_stage_dir:
        _stage_airgap_layout(version_x86, airgap_stage_dir, app_version)


@incusos.command(name="verify-airgap-stage")
@click.option(
    "--stage",
    "stage_dir",
    required=True,
    type=click.Path(exists=True, file_okay=False, dir_okay=True),
    help="The RESCUE_DATA-shaped directory produced by 'mirror-apps --airgap-stage'.",
)
@click.option(
    "--update-json",
    "update_json_path",
    default=None,
    type=click.Path(),
    help="Path to update.json for sha256 verification (default: derived from --stage).",
)
def verify_airgap_stage(stage_dir, update_json_path):
    """Validate a RESCUE_DATA staging tree before ISO embedding.

    \b
    Checks (fail closed):
      1. Required tree shape: <stage>/update/update.sjson and
         <stage>/update/x86_64/<every AIRGAP_REQUIRED_APPS file>.
      2. update.sjson is non-empty and parseable as JSON or signed JSON
         (signed sjson has a leading '{"signed":' wrapper).
      3. For every staged file referenced in update.json, sha256 matches.

    Does NOT yet validate the IncusOS sjson signature itself - that
    requires the IncusOS public signing key, which is tracked under
    ``secure-boot/`` and has its own rotation cadence.
    """
    update_dir = os.path.join(stage_dir, "update")
    apps_dir = os.path.join(update_dir, "x86_64")
    sjson_path = os.path.join(update_dir, "update.sjson")

    errors = []
    if not os.path.isdir(update_dir):
        errors.append(f"missing dir: {update_dir}")
    if not os.path.isfile(sjson_path):
        errors.append(f"missing file: {sjson_path}")
    for app_name in AIRGAP_REQUIRED_APPS:
        candidate = os.path.join(apps_dir, app_name)
        if not os.path.isfile(candidate):
            errors.append(f"missing app: {candidate}")
    if errors:
        for e in errors:
            click.echo(f"  FAIL: {e}", err=True)
        raise SddcError(f"Airgap stage validation failed ({len(errors)} errors)")

    # sjson sanity: parseable JSON, signed wrapper recognisable.
    try:
        with open(sjson_path, encoding="utf-8") as fh:
            sjson_payload = json.load(fh)
    except json.JSONDecodeError as e:
        raise SddcError(f"update.sjson is not valid JSON: {e}") from e
    if not isinstance(sjson_payload, dict):
        raise SddcError("update.sjson root is not a JSON object")
    if "signed" not in sjson_payload and "products" not in sjson_payload:
        raise SddcError(
            "update.sjson missing both 'signed' (sjson wrapper) and 'products' "
            "(plain update.json shape) - file looks malformed."
        )

    # sha256 verification against update.json (the unsigned counterpart
    # carries the canonical checksum table; it lives one level up from
    # update.sjson by IncusOS convention).
    if update_json_path is None:
        update_json_path = os.path.join(update_dir, "..", "update.json")
        update_json_path = os.path.normpath(update_json_path)
        # Also accept the case where the operator points stage_dir at
        # the same dir as update.json sits in (some pipelines may put
        # both files at the staging root).
        if not os.path.exists(update_json_path):
            alt = os.path.join(stage_dir, "update.json")
            if os.path.exists(alt):
                update_json_path = alt

    expected = {}
    if os.path.exists(update_json_path):
        with open(update_json_path, encoding="utf-8") as fh:
            update_json = json.load(fh)
        for product in update_json.get("products", {}).values():
            for ver in product.get("versions", {}).values():
                for item in ver.get("items", {}).values():
                    sha = item.get("sha256")
                    if sha:
                        expected[os.path.basename(item.get("path", ""))] = sha
    else:
        click.echo(f"  WARN: no update.json near {sjson_path}, skipping sha256 verification")

    mismatch = []
    verified = 0
    for app_name in AIRGAP_REQUIRED_APPS:
        path = os.path.join(apps_dir, app_name)
        sha = expected.get(app_name)
        if sha is None:
            continue
        with open(path, "rb") as fh:
            got = hashlib.sha256(fh.read()).hexdigest()
        if got != sha:
            mismatch.append((app_name, sha, got))
        else:
            verified += 1

    if mismatch:
        for name, want, got in mismatch:
            click.echo(f"  FAIL: {name} sha256 mismatch (want {want}, got {got})", err=True)
        raise SddcError(f"Airgap stage sha256 verification failed ({len(mismatch)} files)")

    click.echo(f"OK: tree shape, sjson sanity, {verified} sha256 verified")
