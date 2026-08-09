"""sddc aidp host install - idempotent amd-gaming host setup for the aidp stack.

Every step is check-then-fix and prints ``changed`` or ``ok``, so a second run
is a no-op that reports all ``ok``. Covers the host-side scaffolding the k3s pods
and the boot flow depend on: scratch + data directories, the self-signed cert,
the NAS automount, the GPU exporter unit, the boot unit, driver pinning, and the
podman-auto-update / journald hardening.
"""

from __future__ import annotations

import getpass
import os
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

import click

from sddc.commands.aidp._core import _sudo
from sddc.commands.aidp._group import aidp
from sddc.output import SddcError

# MinIO runs with fsGroup 1000, so its scratch trees must be owned 1000:1000.
_FSGROUP_UID = 1000
_FSGROUP_GID = 1000

_SCRATCH_AIDP = Path("/scratch/aidp")
_SCRATCH_SUBDIRS = ("minio", "elasticsearch", "milvus", "corpus", "cuda-cache", "video-spool")
_SCRATCH_HF = Path("/scratch/huggingface")
_DATA_PG = Path("/data/aidp/postgres")
_CERT_DIR = Path("/data/aidp/certs")
# cert.pem/key.pem, not tls.crt/tls.key: the aidp chart's UI deployment
# hardcodes /appliance-certs/cert.pem + key.pem (the GB10 appliance-cert
# contract), so the hostPath mount must satisfy those exact names.
_CERT_CRT = _CERT_DIR / "cert.pem"
_CERT_KEY = _CERT_DIR / "key.pem"

# The site NAS export is site-specific, so it comes from the environment
# with a neutral fallback rather than a hardcoded hostname.
_NAS_DEFAULT_EXPORT = os.environ.get("SDDC_AIDP_NAS_EXPORT", "nas.internal:/mnt/tank/aidp")
_NAS_MOUNTPOINT = Path("/mnt/aidp")
_MOUNT_UNIT = Path("/etc/systemd/system/mnt-aidp.mount")
_AUTOMOUNT_UNIT = Path("/etc/systemd/system/mnt-aidp.automount")

_NVMON_UNIT = Path("/etc/systemd/system/aidp-nv-monitor.service")
_BOOT_UNIT = Path("/etc/systemd/system/sddc-aidp-boot.service")
_JOURNALD_DROPIN = Path("/etc/systemd/journald.conf.d/aidp.conf")

_NVIDIA_DRIVER_GLOBS = ("nvidia-driver-*", "nvidia-dkms-*", "linux-modules-nvidia-*")


# ---------------------------------------------------------------------------
# small idempotency helpers
# ---------------------------------------------------------------------------


def _read_root(path: Path) -> str | None:
    """Read a possibly root-owned file; None if absent/unreadable."""
    p = subprocess.run(["sudo", "cat", str(path)], capture_output=True, text=True, check=False)
    return p.stdout if p.returncode == 0 else None


def _ensure_dir(path: Path, mode: str, uid: int | None = None, gid: int | None = None) -> bool:
    """Create/normalize a directory (mode + optional owner); return True if changed."""
    changed = False
    try:
        st = path.stat()
        if stat.S_IMODE(st.st_mode) != int(mode, 8):
            changed = True
        if uid is not None and st.st_uid != uid:
            changed = True
        if gid is not None and st.st_gid != gid:
            changed = True
    except OSError:
        changed = True
    if not changed:
        return False
    args = ["install", "-d", "-m", mode]
    if uid is not None:
        args += ["-o", str(uid)]
    if gid is not None:
        args += ["-g", str(gid)]
    args.append(str(path))
    rc, out = _sudo(*args)
    if rc != 0:
        raise SddcError(f"mkdir {path} failed: {out[:200]}")
    return True


def _write_root_file(path: Path, content: str, mode: str = "0644") -> bool:
    """Write a root-owned file only when its content differs; return True if changed."""
    if _read_root(path) == content:
        return False
    _sudo("mkdir", "-p", str(path.parent))
    rc, out = _sudo("tee", str(path), stdin=content)
    if rc != 0:
        raise SddcError(f"writing {path} failed: {out[:200]}")
    _sudo("chmod", mode, str(path))
    return True


def _systemctl(*args: str) -> tuple[int, str]:
    return _sudo("systemctl", *args)


def _primary_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return "127.0.0.1"


# ---------------------------------------------------------------------------
# steps
# ---------------------------------------------------------------------------


def _step_scratch_dirs() -> bool:
    changed = _ensure_dir(_SCRATCH_AIDP, "0755", _FSGROUP_UID, _FSGROUP_GID)
    for sub in _SCRATCH_SUBDIRS:
        changed |= _ensure_dir(_SCRATCH_AIDP / sub, "0755", _FSGROUP_UID, _FSGROUP_GID)
    changed |= _ensure_dir(_SCRATCH_HF, "0755", _FSGROUP_UID, _FSGROUP_GID)
    return changed


def _step_postgres_dir() -> bool:
    return _ensure_dir(_DATA_PG, "0700")


def _step_self_signed_cert() -> bool:
    """Generate a self-signed cert (SANs: hostname + host IP) only when absent."""
    # 0755, not 0750: the dir holds only public material (cert.pem and the
    # generation CA bundle) that the operator's host CLI must read; key.pem
    # protects itself at 0600 root.
    _ensure_dir(_CERT_DIR, "0755")
    have_crt = subprocess.run(["sudo", "test", "-f", str(_CERT_CRT)], check=False).returncode == 0
    have_key = subprocess.run(["sudo", "test", "-f", str(_CERT_KEY)], check=False).returncode == 0
    if have_crt and have_key:
        return False
    hostname = socket.gethostname()
    ip = _primary_ip()
    tmp = Path(tempfile.mkdtemp(prefix="aidp-cert-"))
    tmp_key, tmp_crt = tmp / "key.pem", tmp / "cert.pem"
    gen = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(tmp_key),
            "-out",
            str(tmp_crt),
            "-days",
            "3650",
            "-subj",
            f"/CN={hostname}",
            "-addext",
            f"subjectAltName=DNS:{hostname},IP:{ip}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if gen.returncode != 0:
        raise SddcError(f"openssl cert generation failed: {gen.stderr.strip()[:200]}")
    _sudo("install", "-D", "-m", "0600", str(tmp_key), str(_CERT_KEY))
    _sudo("install", "-D", "-m", "0644", str(tmp_crt), str(_CERT_CRT))
    tmp_key.unlink(missing_ok=True)
    tmp_crt.unlink(missing_ok=True)
    tmp.rmdir()
    return True


def _mount_unit_text(nas_export: str) -> str:
    return (
        "[Unit]\n"
        f"Description=AIDP NAS share ({nas_export})\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Mount]\n"
        f"What={nas_export}\n"
        f"Where={_NAS_MOUNTPOINT}\n"
        "Type=nfs4\n"
        "Options=nfsvers=4.1,nofail,_netdev\n\n"
        "[Install]\n"
        "WantedBy=remote-fs.target\n"
    )


def _automount_unit_text() -> str:
    return (
        "[Unit]\n"
        "Description=AIDP NAS automount\n\n"
        "[Automount]\n"
        f"Where={_NAS_MOUNTPOINT}\n"
        "TimeoutIdleSec=600\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _step_nas_automount(nas_export: str) -> bool:
    changed = _ensure_dir(_NAS_MOUNTPOINT, "0755")
    changed |= _write_root_file(_MOUNT_UNIT, _mount_unit_text(nas_export))
    changed |= _write_root_file(_AUTOMOUNT_UNIT, _automount_unit_text())
    if changed:
        _systemctl("daemon-reload")
    enabled = _systemctl("is-enabled", "mnt-aidp.automount")[1].strip() == "enabled"
    active = _systemctl("is-active", "mnt-aidp.automount")[1].strip() == "active"
    if not (enabled and active):
        _systemctl("enable", "--now", "mnt-aidp.automount")
        changed = True
    return changed


def _nvmon_unit_text() -> str:
    from sddc.commands.monitor import NV_MONITOR_BIN

    # No x86-reusable build path exists in sddc (monitor.py builds nv-monitor only
    # on the aarch64 GB10 or over SSH), so this unit only INVOKES the binary. TODO:
    # build it once with `sddc monitor install`; we deliberately do not build here.
    return (
        "[Unit]\n"
        "Description=AIDP GPU exporter (nv-monitor Prometheus)\n"
        "After=network.target\n\n"
        "[Service]\n"
        f"ExecStart={NV_MONITOR_BIN} -n -p 9101\n"
        "Restart=on-failure\n"
        "RestartSec=10\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _step_nv_monitor_unit() -> bool:
    changed = _write_root_file(_NVMON_UNIT, _nvmon_unit_text())
    if changed:
        _systemctl("daemon-reload")
        click.echo("      note: build the binary once with `sddc monitor install` before starting this unit.")
    return changed


def _boot_unit_text() -> str:
    operator = getpass.getuser()
    return (
        "[Unit]\n"
        "Description=AIDP CPU tier on boot\n"
        "After=k3s.service\n"
        "Wants=k3s.service\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"User={operator}\n"
        "ExecStart=/bin/bash -lc 'sddc aidp up --boot'\n"
        "TimeoutStartSec=600\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _step_boot_unit() -> bool:
    changed = _write_root_file(_BOOT_UNIT, _boot_unit_text())
    if changed:
        _systemctl("daemon-reload")
    if _systemctl("is-enabled", "sddc-aidp-boot.service")[1].strip() != "enabled":
        _systemctl("enable", "sddc-aidp-boot.service")
        changed = True
    return changed


def _installed_nvidia_driver_pkgs() -> list[str]:
    # dpkg-query -W also lists packages dpkg merely knows about (removed,
    # config-files, virtual placeholders like nvidia-dkms-kernel); apt-mark
    # hold rejects those, so keep only genuinely installed ones.
    pkgs: set[str] = set()
    for pattern in _NVIDIA_DRIVER_GLOBS:
        r = subprocess.run(
            ["dpkg-query", "-W", "-f=${Package} ${db:Status-Status}\n", pattern],
            capture_output=True,
            text=True,
            check=False,
        )
        if r.returncode != 0:
            continue
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "installed":
                pkgs.add(parts[0])
    return sorted(pkgs)


def _step_apt_hold_driver() -> bool:
    pkgs = _installed_nvidia_driver_pkgs()
    if not pkgs:
        return False
    held = set(subprocess.run(["apt-mark", "showhold"], capture_output=True, text=True, check=False).stdout.split())
    to_hold = [p for p in pkgs if p not in held]
    if not to_hold:
        return False
    rc, out = _sudo("apt-mark", "hold", *to_hold)
    if rc != 0:
        raise SddcError(f"apt-mark hold failed: {out[:200]}")
    return True


def _step_disable_podman_auto_update() -> bool:
    unit = "podman-auto-update.timer"
    state = _systemctl("is-enabled", unit)[1].strip()
    if state in ("", "not-found") or "not-found" in state:
        return False  # podman not installed - nothing to disable
    active = _systemctl("is-active", unit)[1].strip() == "active"
    if state not in ("enabled", "enabled-runtime") and not active:
        return False
    _systemctl("disable", "--now", unit)
    return True


def _step_journald_cap() -> bool:
    content = "[Journal]\nSystemMaxUse=2G\n"
    changed = _write_root_file(_JOURNALD_DROPIN, content)
    if changed:
        _systemctl("restart", "systemd-journald")
    return changed


@aidp.group("host")
def host() -> None:
    """Host-side setup for the amd-gaming aidp box."""


@host.command("install")
@click.option(
    "--nas-export",
    default=_NAS_DEFAULT_EXPORT,
    show_default=True,
    help="NFS export mounted at /mnt/aidp (host:/path; the pool is site-specific).",
)
def host_install(nas_export: str) -> None:
    """Idempotent amd-gaming host setup. Each step prints changed/ok; re-run is a no-op."""
    click.secho("=== aidp host install ===", bold=True)
    steps: list[tuple[str, object]] = [
        ("scratch dirs (/scratch/aidp/*, /scratch/huggingface; 1000:1000)", _step_scratch_dirs),
        ("/data/aidp/postgres (mode 0700)", _step_postgres_dir),
        ("self-signed cert (/data/aidp/certs)", _step_self_signed_cert),
        ("NAS automount (/mnt/aidp)", lambda: _step_nas_automount(nas_export)),
        ("nv-monitor exporter unit", _step_nv_monitor_unit),
        ("sddc-aidp-boot.service", _step_boot_unit),
        ("apt-mark hold NVIDIA driver", _step_apt_hold_driver),
        ("disable podman-auto-update.timer", _step_disable_podman_auto_update),
        ("journald SystemMaxUse=2G", _step_journald_cap),
    ]
    any_changed = False
    for label, fn in steps:
        try:
            changed = bool(fn())  # type: ignore[operator]
        except SddcError:
            raise
        except Exception as e:
            raise SddcError(f"{label}: {e}") from e
        any_changed = any_changed or changed
        click.secho(f"  [{'changed' if changed else 'ok'}] {label}", fg="yellow" if changed else "green")
    click.secho(
        f"\naidp host install complete ({'changes applied' if any_changed else 'already converged'}).",
        fg="green",
    )
