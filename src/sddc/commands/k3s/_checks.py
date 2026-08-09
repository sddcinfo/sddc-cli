"""sddc k3s - preflight check helpers (pure, no Click).

Split out of ``_core.py`` so that module stays under the 1000-line hard limit.
Each helper is self-contained and returns ``(ok, detail)``. ``_core`` re-imports
these names so the public ``k3s._core`` interface is unchanged.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def _check_nvidia_driver() -> tuple[bool, str]:
    """Check NVIDIA driver version >= 580 via nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return False, "nvidia-smi failed"
        version_str = result.stdout.strip().split(".")[0]
        try:
            version = int(version_str)
        except ValueError:
            return False, f"cannot parse driver version: {version_str!r}"
        if version < 580:
            return False, f"driver version {version} < 580"
        return True, f"driver version {version_str}"
    except FileNotFoundError:
        return False, "nvidia-smi not found"
    except subprocess.TimeoutExpired:
        return False, "nvidia-smi timed out"
    except Exception as e:
        return False, str(e)


def _check_cuda() -> tuple[bool, str]:
    """Check CUDA toolkit availability."""
    for cmd in ("nvcc",):
        if shutil.which(cmd):
            return True, f"{cmd} found"
    # CUDA may be available without nvcc (runtime only).
    if Path("/usr/local/cuda").exists():
        return True, "/usr/local/cuda exists"
    return False, "CUDA toolkit not found"


def _check_command(name: str) -> tuple[bool, str]:
    """Check if a command is available on PATH."""
    if shutil.which(name):
        return True, f"{name} found"
    return False, f"{name} not found"


def _check_disk_space(path: str = "/data", min_gb: int = 150) -> tuple[bool, str]:
    """Check available disk space via os.statvfs."""
    try:
        st = os.statvfs(path)
        available_gb = (st.f_bavail * st.f_frsize) / (1024**3)
        if available_gb < min_gb:
            return False, f"{available_gb:.1f} GB free on {path} (need {min_gb} GB)"
        return True, f"{available_gb:.1f} GB free on {path}"
    except OSError as e:
        return False, f"statvfs({path!r}) failed: {e}"


def _check_ram(min_gb: int = 10) -> tuple[bool, str]:
    """Check available RAM via /proc/meminfo."""
    try:
        with open("/proc/meminfo") as f:
            info = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    value = int(parts[1])  # kB
                    info[key] = value
        total_gb = info.get("MemTotal", 0) / (1024**2)
        available_gb = info.get("MemAvailable", 0) / (1024**2)
        if available_gb < min_gb:
            return False, f"{available_gb:.1f} GB available RAM (need {min_gb} GB)"
        return True, f"{available_gb:.1f} GB available RAM / {total_gb:.0f} GB total"
    except Exception as e:
        return False, f"cannot read /proc/meminfo: {e}"


def _check_arch() -> tuple[bool, str]:
    """Check aarch64 architecture (the default GB10 profile)."""
    return _check_arch_profile("gb10")


def _check_arch_profile(profile: str = "gb10") -> tuple[bool, str]:
    """Architecture check honoring the deploy profile.

    The GB10 is aarch64-only, so the `gb10` profile keeps the hard aarch64
    requirement. The x86 profile (`amd` = amd-gaming; `cloud` is its legacy
    alias, also covering a single-box GPU VM) is arch-agnostic - x86_64
    (sm_86/sm_89 builds) OR aarch64 - so an x86 GPU box is not rejected for not
    being a GB10. The per-target container image is what actually carries the
    arch; this gate only fails on something neither side can run."""
    try:
        arch = subprocess.run(["uname", "-m"], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception as e:
        return False, str(e)
    if profile == "gb10":
        if arch == "aarch64":
            return True, arch
        return False, f"expected aarch64 (gb10 profile), got {arch}"
    # amd / cloud (x86) profile: accept any GPU-host arch we build images for.
    if arch in ("x86_64", "amd64", "aarch64"):
        return True, arch
    return False, f"unsupported arch {arch} (amd/cloud profile expects x86_64 or aarch64)"
