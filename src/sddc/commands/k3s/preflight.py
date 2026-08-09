"""sddc k3s preflight - verify GB10 readiness for k3s deployment."""

from __future__ import annotations

from pathlib import Path

import click

from sddc.commands.k3s._core import (
    _check_arch_profile,
    _check_command,
    _check_cuda,
    _check_disk_space,
    _check_nvidia_driver,
    _check_ram,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
@click.option("--fix", is_flag=True, help="Print remediation commands for failed checks.")
@click.option(
    "--profile",
    type=click.Choice(["gb10", "amd", "cloud"], case_sensitive=False),
    default="gb10",
    show_default=True,
    help="Target profile. gb10 = aarch64 + disk on /; "
    "amd = x86_64-or-aarch64 GPU box (amd-gaming / cloud VM) + working disk on /scratch "
    "(cloud is a legacy alias for amd).",
)
def preflight(fix: bool, profile: str) -> None:
    """Verify a GPU host's readiness for k3s deployment.

    \b
    Checks (gb10 profile):
      - NVIDIA driver >= 580
      - CUDA toolkit available
      - Docker installed and running
      - Disk space >= 150 GB on /
      - RAM >= 10 GB available (k3s control plane is lightweight; GPU memory is the primary constraint)
      - aarch64 architecture
      - kubectl available (after k3s install)

    The `amd` profile (amd-gaming; `cloud` is its legacy alias) relaxes the
    aarch64 gate to x86_64-or-aarch64 and checks the working disk on /scratch
    instead of /.
    """
    # The x86 (amd/cloud) profile's working storage lives on the RAID0 /scratch
    # (amd-gaming), not the root volume; fall back to / if /scratch is absent.
    disk_path = "/scratch" if (profile in ("amd", "cloud") and Path("/scratch").exists()) else "/"
    # The amd profile builds images with rootless buildah (aidp images build)
    # and runs everything under k3s containerd; docker never enters the picture
    # there, so requiring it would fail a correctly provisioned box.
    if profile == "amd":
        builder_check = ("buildah installed", lambda: _check_command("buildah"))
    else:
        builder_check = ("Docker installed", lambda: _check_command("docker"))
    checks = [
        ("NVIDIA driver >= 580", _check_nvidia_driver),
        ("CUDA toolkit", _check_cuda),
        builder_check,
        (f"Disk space (>= 150 GB on {disk_path})", lambda: _check_disk_space(disk_path, 150)),
        ("RAM (>= 10 GB available)", lambda: _check_ram(10)),
        (f"architecture ({profile} profile)", lambda: _check_arch_profile(profile)),
    ]

    # kubectl is bundled with k3s - only check if k3s is already installed.
    if Path("/usr/local/bin/k3s").exists():
        checks.append(("kubectl available", lambda: _check_command("kubectl")))

    click.echo(f"=== k3s preflight ({profile} profile) ===")
    failed: list[str] = []
    for name, check_fn in checks:
        ok, detail = check_fn()
        mark = "PASS" if ok else "FAIL"
        click.echo(f"  [{mark}] {name} - {detail}")
        if not ok:
            failed.append(name)

    if failed:
        if fix:
            click.echo("\n--- Remediation ---")
            for name in failed:
                _print_remediation(name)
        raise SddcError(f"{len(failed)} preflight check(s) failed - resolve before `sddc k3s install`.")

    click.echo("\nPreflight OK.")


def _print_remediation(name: str) -> None:
    """Print remediation commands for a failed check. Matches on a substring of
    the check name so the dynamic, profile-parameterized names (e.g. "Disk space
    (>= 150 GB on /scratch)", "architecture (cloud profile)") still resolve."""
    remediations = {
        "NVIDIA driver": "  Update NVIDIA driver to >= 580 (e.g. via nvidia-driver-580 package).",
        "CUDA toolkit": "  Install CUDA toolkit: sudo apt install nvidia-cuda-toolkit",
        "Docker installed": "  Install Docker: sudo apt install docker.io && sudo systemctl enable --now docker",
        "buildah installed": "  Install buildah: sudo apt install buildah",
        "Disk space": "  Free disk space (or expand the volume) on the path shown above.",
        "RAM": "  Close memory-hungry processes. Note: GPU memory (unified) is the primary constraint on GB10; k3s control plane uses ~500 MB CPU RAM.",
        "architecture": "  gb10 profile requires aarch64; amd/cloud profile requires x86_64 or aarch64.",
        "kubectl available": '  Install kubectl: curl -LO "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/$(uname -m | sed s/x86_64/amd64/;s/aarch64/arm64/)/kubectl" && sudo install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl',
    }
    for key, text in remediations.items():
        if key in name:
            click.echo(text)
            return
    click.echo("  Check manually.")
