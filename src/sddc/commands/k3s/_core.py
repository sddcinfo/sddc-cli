"""sddc k3s - shared constants + pure/impure helpers (no Click).

Every helper is idempotent and safe to re-run. No shell scripts.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
from pathlib import Path

import click

# Re-exported so importers of ``k3s._core`` keep resolving these helpers.
from sddc.commands.k3s._checks import (
    _check_arch as _check_arch,
)
from sddc.commands.k3s._checks import (
    _check_arch_profile as _check_arch_profile,
)
from sddc.commands.k3s._checks import (
    _check_command as _check_command,
)
from sddc.commands.k3s._checks import (
    _check_cuda as _check_cuda,
)
from sddc.commands.k3s._checks import (
    _check_disk_space as _check_disk_space,
)
from sddc.commands.k3s._checks import (
    _check_nvidia_driver as _check_nvidia_driver,
)
from sddc.commands.k3s._checks import (
    _check_ram as _check_ram,
)

# k3s server config generation lives in _config.py (keeps _core under the line
# limit); re-exported here so existing `from ._core import …` call sites work.
from sddc.commands.k3s._config import (
    _K3S_CONFIG_YAML as _K3S_CONFIG_YAML,
)
from sddc.commands.k3s._config import (
    _build_k3s_config as _build_k3s_config,
)
from sddc.commands.k3s._config import (
    _write_k3s_config as _write_k3s_config,
)
from sddc.commands.k3s._config import (
    reconcile_k3s_config as reconcile_k3s_config,
)

# Kubeconfig helpers live in their own module (keeps _core under the line limit);
# re-exported here so existing `from ._core import …` call sites keep working.
from sddc.commands.k3s._kubeconfig import (
    K3S_KUBECONFIG,  # noqa: F401  (re-export)
    _env_for_kubeconfig,
    _k3s_kubeconfig,
    _setup_operator_kubeconfig,
)

# Repo + Helm-chart discovery lives in _repos.py (keeps _core under the line
# limit); re-exported here so existing `from ._core import …` call sites work.
from sddc.commands.k3s._repos import (
    _aidp_helm_chart_path as _aidp_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _autosre_helm_chart_path as _autosre_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _autosre_root as _autosre_root,
)
from sddc.commands.k3s._repos import (
    _autoswe_helm_chart_path as _autoswe_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _autoswe_root as _autoswe_root,
)
from sddc.commands.k3s._repos import (
    _helm_chart_path as _helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _imagegen_helm_chart_path as _imagegen_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _meeting_scribe_root as _meeting_scribe_root,
)
from sddc.commands.k3s._repos import (
    _repo_wiki_helm_chart_path as _repo_wiki_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _repos_base as _repos_base,
)
from sddc.commands.k3s._repos import (
    _splatfarm_helm_chart_path as _splatfarm_helm_chart_path,
)
from sddc.commands.k3s._repos import (
    _splatfarm_root as _splatfarm_root,
)
from sddc.net import resumable_download, url_read
from sddc.output import SddcError

# Kubernetes namespace and release name.
K3S_NAMESPACE = "meeting-scribe"
K3S_RELEASE = "meeting-scribe"

# k3s paths.
K3S_BIN = "/usr/local/bin/k3s"
K3S_MANIFESTS = "/var/lib/rancher/k3s/server/manifests"
K3S_SERVICE = "k3s"

# NVIDIA paths.
NVIDIA_CONTAINER_TOOLKIT_REPO = "https://nvidia.github.io/libnvidia-container"
KUBECTL_PATH = shutil.which("kubectl") or "/usr/local/bin/kubectl"
CRICTL_PATH = shutil.which("crictl") or "/usr/local/bin/crictl"


# ---------------------------------------------------------------------------
# Idempotent step orchestrator (mirrors sddc.tools.steps._run_step)
# ---------------------------------------------------------------------------


def _sddc_bin() -> str:
    return shutil.which("sddc") or "sddc"


def _run_step(label: str, args: list[str], timeout: int = 1800) -> None:
    """Run an ``sddc …`` step, streaming output; raise on failure."""
    click.echo(f"\n=== {label} ===")
    click.echo(f"    $ {' '.join(args)}")
    try:
        result = subprocess.run([_sddc_bin(), *args], timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise SddcError(f"{label}: timed out after {timeout}s") from e
    if result.returncode != 0:
        raise SddcError(f"{label}: failed (exit {result.returncode}) - see output above.")


# ---------------------------------------------------------------------------
# k3s installation helpers
# ---------------------------------------------------------------------------


def _k3s_installed() -> bool:
    """Check if k3s binary is installed and service is active."""
    return Path(K3S_BIN).exists()


def _k3s_service_active() -> bool:
    """Check if k3s systemd service is active."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", K3S_SERVICE],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.stdout.strip() == "active"
    except Exception:
        return False


# Compose-era daemons. k3s ships and runs its OWN embedded containerd
# (/run/k3s/containerd) - these standalone units bind nothing and run no
# containers on a k3s-only box. Leaving them enabled lets a stray `docker
# compose` resurrect the eradicated localhost backend path, so we mask them.
_LEGACY_RUNTIME_UNITS = ("docker.service", "docker.socket", "containerd.service")


def mask_legacy_container_runtimes() -> bool:
    """Disable + mask the standalone docker/containerd daemons (k3s-only invariant).

    k3s' embedded containerd is a child of the k3s process, NOT the systemd
    ``containerd.service``, so masking the system units never touches the
    runtime that actually serves the pods. Idempotent - skips units that are
    already masked or were never installed. Returns True if any unit changed.
    """
    changed = False
    for unit in _LEGACY_RUNTIME_UNITS:
        state = subprocess.run(
            ["systemctl", "is-enabled", unit], capture_output=True, text=True, check=False
        ).stdout.strip()
        if state == "masked":
            continue
        present = (
            subprocess.run(["systemctl", "cat", unit], capture_output=True, text=True, check=False).returncode == 0
        )
        if not present:
            continue  # clean box that never had docker - nothing to mask
        subprocess.run(
            ["sudo", "systemctl", "disable", "--now", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        subprocess.run(
            ["sudo", "systemctl", "mask", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        changed = True
    return changed


_K3S_VERSION = "v1.35.5+k3s1"
_K3S_RELEASE = f"https://github.com/k3s-io/k3s/releases/download/{_K3S_VERSION}"


def _k3s_binary_asset() -> str:
    """The k3s release binary asset for this machine's architecture.

    aarch64 (the GB10 appliance) pulls ``k3s-arm64``; x86_64 (amd-gaming, a cloud
    GPU VM) pulls the unsuffixed ``k3s``. Read at call time (not baked into a
    module constant) so the same binary serves both arches and the fetch is
    testable by patching ``platform.machine``.
    """
    return "k3s-arm64" if platform.machine() == "aarch64" else "k3s"


def _k3s_sha_asset() -> str:
    """The k3s checksum manifest for this machine's architecture.

    Matches the per-arch upstream naming: ``sha256sum-arm64.txt`` on aarch64,
    ``sha256sum-amd64.txt`` on x86_64.
    """
    return "sha256sum-arm64.txt" if platform.machine() == "aarch64" else "sha256sum-amd64.txt"


def _k3s_binary_url() -> str:
    return f"{_K3S_RELEASE}/{_k3s_binary_asset()}"


def _k3s_sha_url() -> str:
    return f"{_K3S_RELEASE}/{_k3s_sha_asset()}"


def _download_k3s_binary(dest: Path) -> tuple[bool, str]:
    """Download + sha256-verify the k3s binary with a resumable, retrying fetch.

    We install with ``INSTALL_K3S_SKIP_DOWNLOAD=true`` (the installer then skips
    its own checksum step), so this fetch is the only integrity gate before the
    binary is copied into ``/usr/local/bin``. Arch-aware: the asset + checksum
    manifest are resolved from ``platform.machine`` (arm64 on the GB10, amd64
    on amd-gaming / cloud).
    """
    click.echo(f"  Downloading k3s binary from GitHub ({_K3S_VERSION}, {_k3s_binary_asset()}) ...")
    return resumable_download(
        _k3s_binary_url(),
        dest,
        label="k3s binary",
        sha256_url=_k3s_sha_url(),
        sha_asset=_k3s_binary_asset(),
        executable=True,
    )


def _install_k3s() -> tuple[bool, str]:
    """Install k3s via the official install script.

    We pre-stage the k3s binary ourselves with a resumable, sha256-verified fetch,
    then run the install script with ``INSTALL_K3S_SKIP_DOWNLOAD=true``. The
    script's own embedded download restarts from byte 0 on every retry, so it
    never finishes on a link that drops connections partway through the ~60 MB
    transfer. Staging first lets us resume across drops (and verify the binary).

    Returns (success, detail).
    """
    if _k3s_service_active():
        return True, "k3s service already active"

    # Write config.yaml first so k3s picks up the correct CIDRs on first boot.
    _write_k3s_config()

    click.echo("Installing k3s ...")
    try:
        import tempfile

        tmp_dir = Path(tempfile.mkdtemp())
        tmp_script = tmp_dir / "k3s-install.sh"

        # The installer script is tiny and has no published checksum (vendor
        # bootstrap), so a fresh retrying read is the right tool.
        try:
            tmp_script.write_bytes(url_read("https://get.k3s.io"))
        except OSError as e:
            return False, f"installer script download failed: {e}"

        # Stage + verify the binary ourselves so the install script never has to
        # pull it over the flaky link.
        tmp_binary = tmp_dir / _k3s_binary_asset()
        ok, detail = _download_k3s_binary(tmp_binary)
        if not ok:
            tmp_script.unlink(missing_ok=True)
            return False, detail
        subprocess.run(
            ["sudo", "cp", str(tmp_binary), "/usr/local/bin/k3s"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["sudo", "chmod", "755", "/usr/local/bin/k3s"],
            check=True,
            capture_output=True,
        )
        install_result = subprocess.run(
            ["sudo", "INSTALL_K3S_SKIP_DOWNLOAD=true", "sh", str(tmp_script)],
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "INSTALL_K3S_SKIP_DOWNLOAD": "true"},
        )

        tmp_script.unlink(missing_ok=True)

        if install_result.returncode != 0:
            return False, f"k3s install failed: {install_result.stderr[:500]}"

        # Give the invoking operator a private kubeconfig so `kubectl`/`helm`
        # run without sudo. (A chmod on k3s.yaml does NOT persist - k3s rewrites
        # it to root:root 0600 on every restart - and 0644 would expose
        # cluster-admin to every local user.)
        ok, detail = _setup_operator_kubeconfig()
        if not ok:
            return False, f"k3s installed but operator kubeconfig setup failed: {detail}"

        return True, "k3s installed"
    except subprocess.TimeoutExpired:
        return False, "k3s install timed out"
    except Exception as e:
        return False, str(e)


def _uninstall_k3s() -> tuple[bool, str]:
    """Uninstall k3s using the bundled uninstall script.

    Returns (success, detail).
    """
    uninstall = Path("/usr/local/bin/k3s-uninstall.sh")
    if not uninstall.exists():
        return True, "k3s not installed (no uninstall script found)"

    click.echo("Uninstalling k3s ...")
    try:
        result = subprocess.run(
            ["sudo", "sh", str(uninstall)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            return False, f"k3s uninstall failed: {result.stderr[:300]}"
        return True, "k3s uninstalled"
    except subprocess.TimeoutExpired:
        return False, "k3s uninstall timed out after 120s"
    except Exception as e:
        return False, str(e)


# NOTE: the k8s NVIDIA device plugin is intentionally NOT installed. GPU
# access uses the passthrough model (runtimeClassName: nvidia +
# NVIDIA_VISIBLE_DEVICES=all), so the single GB10 GPU is shared by all
# inference pods without `nvidia.com/gpu` scheduler accounting. A device
# plugin would only be needed to make the GPU a countable schedulable
# resource - which strands pods on a single-GPU node and buys nothing here.


def _install_nvidia_container_toolkit() -> tuple[bool, str]:
    """Install NVIDIA Container Toolkit for containerd."""
    if shutil.which("nvidia-ctk"):
        return True, "nvidia-ctk already installed"

    click.echo("Installing NVIDIA Container Toolkit ...")

    keyring = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
    repo = NVIDIA_CONTAINER_TOOLKIT_REPO
    try:
        # GPG key: fetch the armored key (retrying) and dearmor it via `sudo gpg`
        # reading stdin.
        gpgkey = url_read(f"{repo}/gpgkey")
        proc = subprocess.run(
            ["sudo", "gpg", "--batch", "--yes", "--dearmor", "-o", keyring],
            input=gpgkey,
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return False, f"gpg --dearmor failed: {proc.stderr.decode()[:200]}"

        # Apt source: fetch the list, pin it to our keyring, write via `sudo tee`.
        source = url_read(f"{repo}/stable/deb/nvidia-container-toolkit.list").decode()
        source = source.replace("deb https://", f"deb [signed-by={keyring}] https://")
        proc = subprocess.run(
            ["sudo", "tee", "/etc/apt/sources.list.d/nvidia-container-toolkit.list"],
            input=source.encode(),
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return False, f"writing apt source failed: {proc.stderr.decode()[:200]}"

        # Install.
        subprocess.run(["sudo", "apt-get", "update"], timeout=120, check=True)
        subprocess.run(
            [
                "sudo",
                "apt-get",
                "install",
                "-y",
                "nvidia-container-toolkit",
            ],
            timeout=120,
            check=True,
        )

        # k3s auto-detects nvidia-container-runtime and regenerates its OWN
        # embedded containerd config from the template on restart, registering
        # the `nvidia` RuntimeClass the inference pods request. We deliberately
        # do NOT `nvidia-ctk runtime configure --runtime=containerd` (that
        # rewrites the standalone /etc/containerd/config.toml) nor restart
        # containerd.service - that daemon is masked on a k3s-only box.
        subprocess.run(["sudo", "systemctl", "restart", "k3s"], timeout=120, check=True)

        return True, "NVIDIA Container Toolkit installed (k3s containerd reconfigured)"
    except subprocess.CalledProcessError as e:
        return False, f"apt install failed (exit {e.returncode})"
    except subprocess.TimeoutExpired:
        return False, "NVIDIA Container Toolkit install timed out"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# NVIDIA CDI specs (GPU passthrough)
# ---------------------------------------------------------------------------

# The CDI specs the nvidia container runtime injects for GPU containers. In CDI
# mode the runtime adds `management.nvidia.com/gpu=all` (the driver-library
# device) to EVERY `runtimeClassName: nvidia` pod. If that spec is absent,
# containerd fails the container at create with a cryptic StartError
# ("unresolvable CDI devices management.nvidia.com/gpu=all") and every GPU pod
# CrashLoops. The GPU Operator normally regenerates these per boot, but this
# passthrough appliance runs no operator, so we generate them here at GPU setup.
# (Field outage 2026-06-17: the coding vLLM and scribe ASR were down 8 days on a
# box whose toolkit predated this, with only /etc/cdi/nvidia.yaml present.)
_CDI_DIR = Path("/etc/cdi")
_CDI_NVIDIA_SPEC = _CDI_DIR / "nvidia.yaml"
_CDI_MGMT_SPEC = _CDI_DIR / "management.yaml"


def ensure_nvidia_cdi_specs() -> tuple[bool, str]:
    """Generate the nvidia + management CDI specs into /etc/cdi (idempotent).

    Safe whether or not the runtime actually uses CDI: the specs sit unused in
    legacy mode and are essential in CDI mode. Must run on EVERY k3s GPU setup,
    including the "nvidia-ctk already installed" path, so a box whose toolkit was
    installed before this logic never sits with a missing management spec.
    """
    if not shutil.which("nvidia-ctk"):
        return True, "nvidia-ctk not present - skipping CDI spec generation"
    if not Path("/dev/nvidiactl").exists() and not Path("/dev/nvidia0").exists():
        return True, "no nvidia device nodes - skipping CDI spec generation"
    subprocess.run(["sudo", "mkdir", "-p", str(_CDI_DIR)], check=False, timeout=30)
    # Per-GPU devices (vendor nvidia.com, class gpu): nvidia.com/gpu=all|<idx>.
    gen = subprocess.run(
        ["sudo", "nvidia-ctk", "cdi", "generate", "--output", str(_CDI_NVIDIA_SPEC)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if gen.returncode != 0:
        return False, f"nvidia.com/gpu CDI generate failed: {gen.stderr[:200]}"
    # The management device (vendor management.nvidia.com). A DISTINCT vendor, so
    # it never conflicts with the per-GPU spec above; --mode=management discovers
    # the driver libraries/binaries (no per-GPU enumeration) and yields the
    # single management.nvidia.com/gpu=all device the runtime injects everywhere.
    mgmt = subprocess.run(
        [
            "sudo",
            "nvidia-ctk",
            "cdi",
            "generate",
            "--mode=management",
            "--vendor=management.nvidia.com",
            "--class=gpu",
            "--output",
            str(_CDI_MGMT_SPEC),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if mgmt.returncode != 0:
        return False, f"management.nvidia.com/gpu CDI generate failed: {mgmt.stderr[:200]}"
    return True, f"nvidia CDI specs generated ({_CDI_NVIDIA_SPEC.name} + {_CDI_MGMT_SPEC.name})"


# ---------------------------------------------------------------------------
# Image import helpers (k3s-native only - Docker is not used)
# ---------------------------------------------------------------------------


def _crictl_image_exists(image_name: str) -> bool:
    """Check if an image is already present in k3s containerd.

    Uses `k3s ctr` - there is no bare ``crictl`` on PATH (k3s bundles it), so the
    old ``crictl`` call always raised and the caller re-imported every image
    (re-unpacking ~24 GB of vllm each run). containerd stores pulled images
    fully-qualified, so match the requested ref against its docker.io/ and
    docker.io/library/ normalizations too.
    """
    try:
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "list", "-q"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    refs = set(result.stdout.split())
    candidates = {image_name, f"docker.io/{image_name}", f"docker.io/library/{image_name}"}
    return bool(refs & candidates)


def _k3s_ctr_pull(image_ref: str) -> tuple[bool, str]:
    """Pull image directly into k3s containerd: `sudo k3s ctr images pull <ref>`."""
    try:
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "pull", image_ref],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            return False, result.stderr[:300]
        return True, f"pulled {image_ref}"
    except subprocess.TimeoutExpired:
        return False, f"k3s ctr images pull timed out for {image_ref}"
    except FileNotFoundError:
        return False, "k3s not found"
    except Exception as e:
        return False, str(e)


def _k3s_ctr_import(data: bytes) -> tuple[bool, str]:
    """Import OCI tar stream into k3s containerd: `sudo k3s ctr images import -`."""
    try:
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "import", "-"],
            input=data,
            capture_output=True,
            timeout=600,
        )
        if result.returncode != 0:
            return False, result.stderr.decode()[:300]
        return True, result.stdout.decode().strip()
    except subprocess.TimeoutExpired:
        return False, "k3s ctr images import timed out"
    except FileNotFoundError:
        return False, "k3s not found"
    except Exception as e:
        return False, str(e)


def _k3s_ctr_import_path(tar_path: Path, *, timeout: int = 1800) -> tuple[bool, str]:
    """Import an OCI tarball from a file path into k3s containerd.

    Unlike ``_k3s_ctr_import`` (which streams ``bytes`` through stdin), this
    points ``k3s ctr`` at the file directly so containerd reads it from disk -
    essential for the multi-GB ML images (scribe-tts/asr, pyannote-diarize are
    24-27 GB) where buffering the whole tar into memory would OOM the box.
    """
    try:
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "import", str(tar_path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            return False, result.stderr.strip()[:300]
        return True, result.stdout.strip()
    except subprocess.TimeoutExpired:
        return False, f"k3s ctr images import timed out after {timeout}s for {tar_path.name}"
    except FileNotFoundError:
        return False, "k3s not found"
    except Exception as e:
        return False, str(e)


def _fetch_oci_tar(url: str) -> tuple[bool, bytes]:
    """Fetch an OCI tar from a URL (provisioning server or HTTPS endpoint).

    Returns (success, tar_bytes_or_error_str).
    Verifies SHA256 if a matching .sha256 URL is reachable.
    """
    import hashlib

    try:
        data = url_read(url, timeout=120)
    except OSError as e:
        return False, str(e).encode()

    sha_url = url + ".sha256" if not url.endswith(".sha256") else url
    try:
        expected_sha = url_read(sha_url, attempts=2, timeout=10).decode().split()[0].strip()
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected_sha:
            return False, f"SHA256 mismatch: expected {expected_sha} got {actual_sha}".encode()
    except OSError:
        pass  # sha256 check is best-effort; missing .sha256 is not a failure

    return True, data


# ---------------------------------------------------------------------------
# Helm helpers
# ---------------------------------------------------------------------------


def _helm_install_chart(
    release: str,
    chart_path: str | Path,
    namespace: str = K3S_NAMESPACE,
    values_file: str | Path | None = None,
    wait_timeout: int = 300,
    extra_args: list[str] | None = None,
) -> tuple[bool, str]:
    """Run helm upgrade --install.

    Returns (success, detail).
    """
    args = [
        "upgrade",
        "--install",
        release,
        str(chart_path),
        "--namespace",
        namespace,
        "--create-namespace",
    ]
    if values_file:
        args += ["--values", str(values_file)]
    if extra_args:
        args += extra_args
    args += ["--wait", "--timeout", f"{wait_timeout}s"]

    helm_cmd = _sudo_if_needed(["helm"] + args)
    env = _env_for_kubeconfig()

    try:
        result = subprocess.run(
            helm_cmd,
            capture_output=True,
            text=True,
            timeout=wait_timeout + 60,
            env=env,
        )
        return result.returncode == 0, (result.stdout or result.stderr)[:500]
    except subprocess.TimeoutExpired:
        return False, f"helm timed out after {wait_timeout + 60}s"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Systemd helpers
# ---------------------------------------------------------------------------


def _reinstall_meeting_scribe_unit() -> None:
    """Regenerate meeting-scribe.service from the current install_service.py template.

    The current template has After=network-online.target and no docker.service After=
    or gb10 up ExecStartPre. Re-installing atomically removes any stale Docker
    dependencies from the on-disk unit without interrupting the running service.
    """
    ms_root = _meeting_scribe_root()
    py = str(ms_root / ".venv" / "bin" / "python3")
    result = subprocess.run(
        [py, "-m", "meeting_scribe", "install-service", "--no-start"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(ms_root),
    )
    if result.returncode != 0:
        raise SddcError(f"meeting-scribe install-service failed:\n{(result.stderr or result.stdout).strip()[:300]}")
    reload = subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    if reload.returncode != 0:
        raise SddcError(f"systemctl daemon-reload failed: {reload.stderr.strip()[:200]}")


def _systemd_restart_unit(unit: str, timeout: int = 120) -> tuple[bool, str]:
    """Restart a systemd user unit and wait for it to reach active state."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "restart", unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


def _systemd_stop_unit(unit: str, timeout: int = 60) -> tuple[bool, str]:
    """Stop a systemd user unit."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "stop", unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


def _systemd_start_unit(unit: str, timeout: int = 120) -> tuple[bool, str]:
    """Start a systemd user unit."""
    try:
        result = subprocess.run(
            ["systemctl", "--user", "start", unit],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


_COMPOSE_WATCHDOG_TIMER = "scribe-compose-watchdog.timer"


def _set_compose_watchdog(enabled: bool) -> tuple[bool, str]:
    """Enable or disable the compose-stack watchdog timer (idempotent).

    The watchdog runs `meeting-scribe gb10 up` on a 60s timer to keep Docker
    containers alive. Must be disabled in k3s mode (no Docker backends) and
    re-enabled on rollback.
    """
    verb = "enable" if enabled else "disable"
    try:
        result = subprocess.run(
            ["systemctl", "--user", verb, "--now", _COMPOSE_WATCHDOG_TIMER],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


def _helm_release_values(release: str, namespace: str) -> dict | None:
    """User-supplied values of a deployed Helm release, or None when absent.

    ``helm get values`` returns only the overrides supplied at install time
    (chart defaults are not included), which is exactly what the validate gate
    needs to decide whether an optional pod (pyannote, tts-trial) was enabled.
    """
    cmd = _sudo_if_needed(["helm", "get", "values", release, "-n", namespace, "-o", "json"])
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
        if result.returncode != 0:
            return None
        import json

        vals = json.loads(result.stdout)
        # `helm get values -o json` prints the literal `null` for a release
        # installed with no overrides.
        return vals if isinstance(vals, dict) else {}
    except Exception:
        return None


def _helm_pyannote_enabled() -> bool:
    """Return True if the deployed Helm release has pyannote enabled."""
    vals = _helm_release_values(K3S_RELEASE, K3S_NAMESPACE) or {}
    return bool(vals.get("pyannote", {}).get("enabled", False))


def _get_service_clusterip(name: str, namespace: str) -> str:
    """Return the ClusterIP for a k8s service, or raise SddcError on failure."""
    cmd = _sudo_if_needed(["kubectl", "get", "svc", name, "-n", namespace, "-o", "jsonpath={.spec.clusterIP}"])
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            env=_env_for_kubeconfig(),
        )
        ip = result.stdout.strip()
        if result.returncode != 0 or not ip or ip == "None":
            raise SddcError(
                f"Could not resolve ClusterIP for service {name} in {namespace}: {result.stderr.strip()[:200]}"
            )
        return ip
    except SddcError:
        raise
    except Exception as e:
        raise SddcError(f"kubectl get svc {name}: {e}") from e


def _health_check_endpoint(url: str, timeout: int = 5) -> tuple[bool, str]:
    """GET /health on a ClusterIP URL; return (ok, detail)."""
    import urllib.error
    import urllib.request

    health_url = url.rstrip("/") + "/health"
    try:
        req = urllib.request.urlopen(health_url, timeout=timeout)  # noqa: S310
        return req.status == 200, f"HTTP {req.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)[:100]


# ---------------------------------------------------------------------------
# Scenario helpers (kubectl for demo bug injection)
# ---------------------------------------------------------------------------


def _run_kubectl_json(
    args: list[str],
    namespace: str | None = None,
    input_data: dict | str | None = None,
) -> tuple[bool, str]:
    """Run kubectl and return (success, stdout_or_stderr)."""

    cmd = ["kubectl"] + args
    if namespace:
        # Insert -n namespace after the verb but before the resource.
        # Common patterns: ["set", "env", "deployment/foo", ...]
        _insert_namespace(cmd, namespace)
    cmd = _sudo_if_needed(cmd)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            input=input_data if isinstance(input_data, str) else None,
            env=_env_for_kubeconfig(),
        )
        if result.returncode != 0:
            return False, result.stderr[:500]
        return True, result.stdout[:500]
    except subprocess.TimeoutExpired:
        return False, "kubectl timed out after 60s"
    except FileNotFoundError:
        return False, "kubectl not found"
    except Exception as e:
        return False, str(e)


def _sudo_if_needed(cmd: list[str]) -> list[str]:
    """Prepend ``sudo -n -E`` when the k3s kubeconfig is not readable by the
    current user.

    ``-n`` (non-interactive) is load-bearing: the operator has NOPASSWD sudo,
    but if cached credentials are ever unavailable, ``-n`` makes sudo fail
    immediately with a clear error instead of blocking on a TTY password
    prompt - these commands frequently run as captured subprocesses with no
    controlling terminal, where an interactive prompt would hang forever.
    """
    kc = _k3s_kubeconfig()
    if kc.exists() and not os.access(kc, os.R_OK):
        return ["sudo", "-n", "-E"] + cmd
    return cmd


def _insert_namespace(cmd: list[str], namespace: str) -> None:
    """Insert -n <namespace> into a kubectl command at the right position.

    kubectl args: [verb, resource-or-flag..., name?, ...]
    We insert -n <ns> after the verb (index 1) if no -n or --namespace flag exists.
    """
    if any(a in ("-n", "--namespace") for a in cmd):
        return  # already has namespace
    cmd.insert(1, "-n")
    cmd.insert(2, namespace)
