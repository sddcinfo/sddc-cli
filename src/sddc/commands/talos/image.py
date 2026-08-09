"""Talos image acquisition: download-image + import-image."""

import json
import subprocess
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

import click
import yaml  # type: ignore[import-untyped]

from sddc.config import load_cluster_config
from sddc.output import SddcError
from sddc.tools.incus import incus_cmd

from ._core import _talos_factory_schematic_id, _talos_section
from ._group import _cluster_arg, _get_cluster, _get_config_dir, _image_alias, talos


@talos.command(name="download-image")
@click.option("--url", default=None, help="Override Talos image download URL.")
@click.option("--force", is_flag=True, help="Re-download even if image exists.")
@click.pass_context
def download_image(ctx, url, force):
    """Download Talos Linux image with DRBD extension.

    \b
    Auto-builds the factory.talos.dev URL from cluster-config:
      talos.version       (e.g. "v1.13.0")
      talos.schematic     (extensions + overlays)

    factory.talos.dev hashes the schematic to a stable ID and serves
    the customised image at:
      https://factory.talos.dev/image/<id>/<version>/nocloud-amd64.raw.xz

    Pass --url to override (e.g. for a hand-built image).
    """
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    image_path = Path(config["images"]["talos_image"])

    if image_path.exists() and not force:
        click.echo(f"Talos image already exists at {image_path}")
        return

    if force and image_path.exists():
        click.echo(f"Removing existing image at {image_path}...")
        image_path.unlink()

    xz_path = Path(str(image_path) + ".xz")

    if not url:
        talos_cfg = _talos_section(config)
        version = talos_cfg.get("version")
        schematic = talos_cfg.get("schematic") or {}
        if not version:
            raise SddcError("talos.version missing from cluster-config.json. Pin a Talos version.")
        if not schematic.get("extensions") and not schematic.get("overlays"):
            raise SddcError("talos.schematic has no extensions/overlays - what would we customise?")
        click.echo("Submitting schematic to factory.talos.dev...")
        sid = _talos_factory_schematic_id(schematic)
        click.echo(f"  schematic id: {sid}")
        url = f"https://factory.talos.dev/image/{sid}/{version}/nocloud-amd64.raw.xz"

    click.echo(f"Downloading Talos image from {url}...")
    if xz_path.exists():
        xz_path.unlink()
    result = subprocess.run(
        ["wget", "-O", str(xz_path), url],
        timeout=900,
    )
    if result.returncode != 0:
        if xz_path.exists():
            xz_path.unlink()
        raise SddcError("Download failed")
    click.echo(f"Decompressing {xz_path}...")
    result = subprocess.run(["xz", "-d", str(xz_path)], capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise SddcError(f"Decompression failed: {result.stderr.strip()}")
    click.echo(f"Image ready at {image_path}")


@talos.command(name="import-image")
@click.option("--force", is_flag=True, help="Re-import even if image exists.")
@click.pass_context
def import_image(ctx, force):
    """Import Talos image into Incus."""
    config_dir = _get_config_dir(ctx)
    config = load_cluster_config(config_dir, _get_cluster(ctx))
    alias = _image_alias(_cluster_arg(ctx))

    if not force:
        ok, stdout, _ = incus_cmd(["image", "list", "--format", "json"], timeout=10)
        if ok:
            images = json.loads(stdout)
            for img in images:
                aliases = [a.get("name", "") for a in img.get("aliases", [])]
                if alias in aliases:
                    click.echo(f"Image '{alias}' already exists in Incus")
                    return

    talos_raw = Path(config["images"]["talos_image"])
    if not talos_raw.exists():
        xz_path = Path(str(talos_raw) + ".xz")
        if xz_path.exists():
            click.echo(f"Decompressing {xz_path}...")
            subprocess.run(["xz", "-d", str(xz_path)], check=True, timeout=300)
        else:
            raise SddcError(f"Talos image not found at {talos_raw}")

    click.echo(f"Importing Talos image from {talos_raw}...")

    # Incus VM images require a unified tarball containing metadata.yaml + rootfs.img (qcow2).
    # The raw disk image must be converted to qcow2 first, then packaged with metadata.
    with tempfile.TemporaryDirectory() as tmpdir:
        tmpdir = Path(tmpdir)

        qcow2_path = tmpdir / "rootfs.img"
        click.echo("  Converting raw disk to qcow2...")
        result = subprocess.run(
            ["qemu-img", "convert", "-f", "raw", "-O", "qcow2", str(talos_raw), str(qcow2_path)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            raise SddcError(
                f"qcow2 conversion failed: {result.stderr.strip()}\nInstall qemu-utils: apt install qemu-utils"
            )

        metadata = {
            "architecture": "x86_64",
            "creation_date": int(datetime.now().timestamp()),
            "properties": {
                "description": "Talos Linux with DRBD extension",
                "os": "Talos",
                "release": "latest",
            },
        }
        metadata_path = tmpdir / "metadata.yaml"
        metadata_path.write_text(yaml.dump(metadata, default_flow_style=False))

        tarball_path = tmpdir / "talos-incus.tar.gz"
        click.echo("  Creating unified tarball...")
        with tarfile.open(str(tarball_path), "w:gz") as tar:
            tar.add(str(metadata_path), arcname="metadata.yaml")
            tar.add(str(qcow2_path), arcname="rootfs.img")

        click.echo("  Importing into Incus...")
        ok, stdout, stderr = incus_cmd(
            ["image", "import", str(tarball_path), "--alias", alias],
            timeout=600,
        )
        if not ok:
            raise SddcError(f"Image import failed: {stderr.strip()}")

    click.echo(f"Talos image imported as '{alias}'")

    ok, stdout, _ = incus_cmd(["image", "info", alias], timeout=10)
    if ok:
        click.echo(stdout)
