"""Shared constants + low-level helpers for `sddc gb10 serve`.

Split out of ``gb10_serve.py`` so that module + ``gb10_serve_iso.py`` stay under
the 1000-line hard limit. This module is the dependency root: it must NOT import
from ``gb10_serve`` or ``gb10_serve_iso`` (one-directional: common ← iso ← serve,
common ← serve).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from sddc.output import SddcError


def _repos_base() -> Path:
    """Base dir the appliance bootstrap clones sibling repos into.

    The GB10 install lays the public repos out under ``/data/repos/<name>``
    (overridable via ``MEETING_SCRIBE_REPO_ROOT`` - the same contract the
    meetingscribe bootstrap + ``k3s/_core`` resolvers honor). Highest-priority
    candidate so ``sddc gb10 serve`` resolves charts/wheelhouses on the appliance.
    """
    return Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", "/data/repos")).expanduser()


_PROVISION_NAMESPACE = "gb10-provision"
_PROVISION_RELEASE = "gb10-provision"
_DEFAULT_DATA_PATH = Path("/data/provision")
_LAN_IP = "10.88.0.1"
_LAN_PREFIX = "10.88.0.1/24"
_DHCP_RANGE = "10.88.0.100,10.88.0.200,12h"
# Persistent NetworkManager profile that pins the direct-mode LAN IP to the
# crossover iface. Managed state: created on direct `serve up`, removed on
# proxy/auto `serve up`, `serve down`, and failed direct runs - so a stale
# static 10.88.0.1 can never be mistaken for a proxy bind address.
_LAN_NM_PROFILE = "sddc-gb10-lan"
# Internal port for provision-api (reached only via nginx proxy_pass). NOT 8080:
# meeting-scribe's host server falls back to 0.0.0.0:8080, and this stack's
# hostNetwork pod binding the same port would collide with it.
_PROVISION_PORT = 8088
_NGINX_HTTP_PORT = 80
# Seed hostname baked into the customized ISO (one ISO serves any box). Cosmetic
# - device identity is the Service-Tag PIN, set per-box by oem-set-identity.sh.
_DEFAULT_HOSTNAME = "gb10-meeting-scribe"

_DEFAULT_BASE_ISO = (
    Path.home() / "Downloads" / "sddc-iso" / "Dell_Pro_Max_with_GB10_FCM1253_WW_DGX_OS7_A01_Recovery_Image.iso"
)

# The whole sddc stack (sddc-cli, meeting-scribe, autosre) is standardized on
# mise-managed python 3.14 - matching the dev box - regardless of the ISO's
# system python (DGX OS 7 / Ubuntu 24.04 ships 3.12). The onboard flow installs
# python3.14 via mise before building any venv.
_STACK_PYTHON = "3.14"

# Known Ubuntu codenames, recorded as ISO metadata only (not the stack python).
_KNOWN_CODENAMES = ("noble", "oracular", "jammy")

# Default platform tag for offline wheel downloads (GB10 is aarch64).

# Legacy fallbacks for the gb10-provision Helm chart. The appliance
# /data/repos/provisioning checkout is prepended at lookup time by
# _helm_chart_path() (honoring MEETING_SCRIBE_REPO_ROOT), so it stays ahead.
_CHART_CANDIDATES = [
    Path.home() / "sddcinfo" / "repos" / "provisioning" / "helm" / "gb10-provision",
    Path("/opt/sddc/provisioning/helm/gb10-provision"),
]


def _chart_candidates() -> list[Path]:
    return [_repos_base() / "provisioning" / "helm" / "gb10-provision", *_CHART_CANDIDATES]


# Payload templates (cloud-init, grub, systemd) shipped inside sddc-cli.
_PAYLOAD_DIR = Path(__file__).resolve().parent.parent / "payloads" / "gb10_provision"

_IMAGES = {
    "gb10-dnsmasq": "sddcinfo/gb10-dnsmasq:dev",
    "gb10-provision-api": "sddcinfo/gb10-provision-api:dev",
}


# ─────────────────────────────────────────────────────────────────────────────
# Generic helpers
# ─────────────────────────────────────────────────────────────────────────────


def _run(args: list[str], timeout: int = 120, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=check)


def _kubectl(args: list[str], *, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess[str]:
    """kubectl with the k3s kubeconfig env (+ sudo -n -E when k3s.yaml is root-only)."""
    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    return subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


def _helm(args: list[str], *, timeout: int = 300, check: bool = False) -> subprocess.CompletedProcess[str]:
    """helm with the k3s kubeconfig env (+ sudo -n -E when k3s.yaml is root-only)."""
    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    return subprocess.run(
        _sudo_if_needed(["helm", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


def _helm_chart_path() -> Path:
    candidates = _chart_candidates()
    for candidate in candidates:
        if (candidate / "Chart.yaml").exists():
            return candidate
    raise SddcError("gb10-provision Helm chart not found. Expected at:\n" + "\n".join(f"  {c}" for c in candidates))


def _find_repo(name: str, *, dir_aliases: tuple[str, ...] = (), extra_paths: tuple[Path, ...] = ()) -> Path:
    """Resolve a repo checkout regardless of host layout.

    `.git` OR `pyproject.toml` is the discovery marker - `sddc-cli` lives inside
    the parent monorepo's `.git` (it has no `.git` of its own), so requiring
    `.git` alone would miss it. The monorepo top-level path covers `sddc-cli`;
    `repos/<n>` covers `meeting-scribe` and `auto-sre`.
    """
    candidates: list[Path] = list(extra_paths)
    for n in (name, *dir_aliases):
        candidates += [
            # Appliance layout first: the bootstrap clones siblings here so a
            # venv-only sddc staging wheelhouses for `gb10 serve` finds them.
            _repos_base() / n,
            Path.home() / "sddcinfo" / "repos" / n,
            Path.home() / "sddcinfo" / n,
            Path.home() / n,
            Path(f"/opt/{n}"),
        ]
    for p in candidates:
        if (p / ".git").exists() or (p / "pyproject.toml").exists():
            return p
    raise SddcError(f"repo {name!r} not found; tried: {[str(p) for p in candidates]}")


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_sha_sidecar(path: Path) -> str:
    sha = _sha256_file(path)
    path.with_suffix(path.suffix + ".sha256").write_text(sha + "\n")
    return sha


def _require_xorriso() -> None:
    if not shutil.which("xorriso"):
        raise SddcError("xorriso not found. Install it: sudo apt install xorriso")


def _iso_extract(iso: Path, iso_path: str, out: Path) -> None:
    """Extract a file or directory tree from an ISO via xorriso osirrox."""
    out.parent.mkdir(parents=True, exist_ok=True)
    result = _run(
        ["xorriso", "-osirrox", "on", "-indev", str(iso), "-extract", iso_path, str(out)],
        timeout=600,
        check=False,
    )
    if result.returncode != 0:
        raise SddcError(f"xorriso extract of {iso_path} failed: {result.stderr[-300:]}")


def _force_unlink(path: Path) -> None:
    """Unlink a possibly read-only file (chmod +w first)."""
    if path.exists() or path.is_symlink():
        path.chmod(0o644)
        path.unlink(missing_ok=True)


def _force_rmtree(path: Path) -> None:
    """rmtree a tree that may contain read-only (0444) files from the ISO."""
    if not path.exists():
        return
    for p in sorted(path.rglob("*"), reverse=True):
        try:
            p.chmod(0o755)
        except OSError:
            pass
    shutil.rmtree(path, ignore_errors=True)
