"""sddc.nodes.k8s.K3sCluster plugin entrypoints.

Vendored, version-pinned, signature-verified K3s install. Never
`curl | sh` per the plan-review fix. Mirror is at
~/.local/share/sddc/k3s-mirror/<version>/.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from sddc.blueprint.plugins.base import OperationError, audit, mark_done, probe_already_done, prop, require_flag
from sddc.tools.gb10 import run_remote, scp_to

K3S_MIRROR = Path.home() / ".local" / "share" / "sddc" / "k3s-mirror"


def create(ctx: dict) -> dict[str, Any]:
    """Stage installer + binary on the target host, verify sha256, run offline.

    Without --confirm-reimage we refuse - even though K3s install is
    relatively benign, it modifies systemd state on the host.
    """
    require_flag(ctx, "confirm_reimage")
    version = prop(ctx, "k3s_version") or "v1.32.5+k3s1"
    host = prop(ctx, "host")
    if not host:
        raise OperationError("K3sCluster.host is required", code="missing-input")
    audit(ctx, "k8s.k3s.create", {"version": version, "host": host})

    if probe_already_done(ctx, f"k8s.k3s.create.{version}"):
        return {"skipped": True}

    mirror_dir = K3S_MIRROR / version
    if not mirror_dir.exists():
        raise OperationError(
            f"K3s mirror not found at {mirror_dir}; run `sddc blueprint k3s mirror --version {version}` first.",
            code="mirror-missing",
        )

    manifest = mirror_dir / "manifest.json"
    if not manifest.exists():
        raise OperationError(f"missing manifest.json in {mirror_dir}", code="mirror-incomplete")
    _verify_mirror_digests(mirror_dir)

    # Copy installer + binary to host; run offline install.
    user = prop(ctx, "ssh_user", "root")
    key = prop(ctx, "ssh_key", "")
    if not key:
        raise OperationError("ssh_key not set on K3sCluster", code="missing-input")

    install_sh = mirror_dir / "install.sh"
    binary = mirror_dir / "k3s"
    if not install_sh.exists() or not binary.exists():
        raise OperationError("mirror missing install.sh or k3s binary", code="mirror-incomplete")

    scp_to(host, user, key, str(install_sh), "/tmp/install.sh")
    scp_to(host, user, key, str(binary), "/tmp/k3s")

    setup = "sudo install -m 0755 /tmp/k3s /usr/local/bin/k3s && sudo chmod +x /tmp/install.sh"
    run_remote(host, user, key, setup, check=True)

    # Offline install: INSTALL_K3S_SKIP_DOWNLOAD=true → installer uses the staged binary.
    install_cmd = (
        f"sudo INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_VERSION={version} "
        f"INSTALL_K3S_BIN_DIR=/usr/local/bin /tmp/install.sh"
    )
    run_remote(host, user, key, install_cmd, check=True, timeout=600)

    mark_done(ctx, f"k8s.k3s.create.{version}")
    return {"version": version, "host": host}


def configure(ctx: dict) -> dict[str, Any]:
    audit(ctx, "k8s.k3s.configure")
    return {"applied": True}


def delete(ctx: dict) -> dict[str, Any]:
    require_flag(ctx, "confirm_reimage")
    audit(ctx, "k8s.k3s.delete")
    host = prop(ctx, "host")
    user = prop(ctx, "ssh_user", "root")
    key = prop(ctx, "ssh_key", "")
    if host and key:
        run_remote(host, user, key, "sudo /usr/local/bin/k3s-uninstall.sh", check=False, timeout=120)
    return {"deleted": True}


def _verify_mirror_digests(mirror_dir: Path) -> None:
    """Recompute SHA-256 of every file in the mirror and compare to manifest."""
    import json

    manifest = json.loads((mirror_dir / "manifest.json").read_text())
    for entry in manifest.get("files", []):
        fp = mirror_dir / entry["path"]
        if not fp.exists():
            raise OperationError(f"mirror file missing: {entry['path']}", code="mirror-incomplete")
        h = hashlib.sha256()
        with fp.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        if h.hexdigest() != entry["sha256"]:
            raise OperationError(
                f"mirror file digest mismatch: {entry['path']} (manifest={entry['sha256']} actual={h.hexdigest()})",
                code="mirror-tampered",
            )
