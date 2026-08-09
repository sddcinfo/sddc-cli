"""sddc k3s gpu-boot - the boot unit that asserts the default GPU mode (coder).

The GB10 persists its last GPU state in etcd, so a box left in `dedicated` (or
imagegen/splat) would boot straight back into it. The appliance default is
`coder` (meeting-scribe shares the GPU with the coding vLLM, the product's normal
mode), so this installs a oneshot systemd unit that waits for the k3s API and then
asserts `coder` on every boot. dedicated / imagegen / splat stay manual, ephemeral
opt-ins that do not survive a reboot.

The unit runs as the appliance operator (delladmin), the single authoritative
driver of GPU modes on the box, so its autosre latch stays consistent.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import click

from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError

_OPERATOR = "delladmin"
_UNIT = "sddc-gpu-boot-default.service"
_UNIT_PATH = Path("/etc/systemd/system") / _UNIT

# The assert command's convergence envelope. The 2026-07-10 boot proved the old
# shape (5 attempts over ~4 min) hopeless against a real outage: k3s flapped for
# 44 minutes (flannel waiting on a default route) and the unit gave up at minute
# 4, leaving the box half-in-aidp with no mode asserted. The envelope now rides
# out that whole class: require the API STABLE for a full minute before each
# attempt, and keep converging for up to an hour.
_STABLE_PROBES = 6
_STABLE_INTERVAL_S = 10
_CONVERGE_DEADLINE_S = 3600
_RETRY_PAUSE_S = 30
_MODE_ATTEMPT_TIMEOUT_S = 2400


def _unit_text() -> str:
    # All gating lives in `sddc k3s gpu-boot assert` (stability-gated, retries
    # for up to an hour), so the unit itself is a thin oneshot. A login shell
    # resolves the operator's mise-managed sddc + kubectl. TimeoutStartSec must
    # outlive the assert's own deadline plus one long mode attempt.
    return (
        "[Unit]\n"
        "Description=GB10 default GPU mode on boot (coder / meeting-scribe)\n"
        "After=k3s.service\n"
        "Wants=k3s.service\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"User={_OPERATOR}\n"
        "ExecStart=/bin/bash -lc 'sddc k3s gpu-boot assert'\n"
        "TimeoutStartSec=7200\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _kubectl_ok(*args: str) -> bool:
    try:
        r = subprocess.run(
            _sudo_if_needed(["kubectl", *args]),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=_env_for_kubeconfig(),
        )
    except OSError, subprocess.SubprocessError:
        return False
    return r.returncode == 0


def _api_stable() -> bool:
    """True once /readyz answers _STABLE_PROBES times in a row.

    One successful probe is not enough: during the 2026-07-10 flannel flap the
    API answered readyz between crashes, the gate passed, and every longer call
    (helm restore) then died mid-flight on a down window. A failure resets the
    streak; gives up (False) after ~5 minutes so the caller can re-check its
    overall deadline.
    """
    streak = 0
    for _ in range(30):
        streak = streak + 1 if _kubectl_ok("get", "--raw=/readyz") else 0
        if streak >= _STABLE_PROBES:
            return True
        time.sleep(_STABLE_INTERVAL_S)
    return False


def _autosre_present() -> bool:
    """The mode switch needs the autosre Deployments to EXIST (presence, not
    readiness): the API can answer /readyz before k3s serves the persisted
    Deployment objects, and `mode coder` refuses ("not deployed") on count 0."""
    return _kubectl_ok("get", "deploy", "-n", "autosre", "-l", "app.kubernetes.io/instance=autosre", "-o", "name")


def _sudo(*args: str, stdin: str | None = None) -> tuple[int, str]:
    p = subprocess.run(["sudo", *args], input=stdin, capture_output=True, text=True, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


@k3s.group("gpu-boot")
def gpu_boot() -> None:
    """Manage the boot unit that asserts the default GPU mode (coder)."""


@gpu_boot.command("assert")
def gpu_boot_assert() -> None:
    """Converge the box to the default mode (coder), patiently.

    Loops for up to an hour: wait for the k3s API to be STABLE (a minute of
    consecutive /readyz successes, not one lucky probe), confirm the autosre
    Deployments are served, then run `sddc k3s mode coder --yes`. A failed
    attempt re-enters the stability gate, so a mid-boot API flap (the
    2026-07-10 flannel outage) delays convergence instead of aborting it.
    """
    import shutil

    sddc_bin = shutil.which("sddc") or str(Path.home() / ".local" / "bin" / "sddc")
    deadline = time.monotonic() + _CONVERGE_DEADLINE_S
    attempt = 0
    while time.monotonic() < deadline:
        if not _api_stable():
            click.echo("k3s API not yet stable; still waiting.")
            continue
        if not _autosre_present():
            click.echo("autosre deployments not served yet; re-entering the stability gate.")
            time.sleep(_RETRY_PAUSE_S)
            continue
        attempt += 1
        try:
            p = subprocess.run(
                [sddc_bin, "k3s", "mode", "coder", "--yes"],
                capture_output=True,
                text=True,
                timeout=_MODE_ATTEMPT_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            click.secho(f"mode coder attempt {attempt} errored: {exc}", fg="yellow")
            time.sleep(_RETRY_PAUSE_S)
            continue
        if p.returncode == 0:
            click.secho(f"default mode asserted (attempt {attempt}).", fg="green")
            return
        click.secho(
            f"mode coder attempt {attempt} failed:\n{(p.stdout + p.stderr).strip()[:500]}",
            fg="yellow",
        )
        time.sleep(_RETRY_PAUSE_S)
    raise SddcError(f"could not assert the default mode within {_CONVERGE_DEADLINE_S}s.")


@gpu_boot.command("install")
def gpu_boot_install() -> None:
    """Install + enable the boot unit (asserts coder on every boot)."""
    rc, out = _sudo("tee", str(_UNIT_PATH), stdin=_unit_text())
    if rc != 0:
        raise SddcError(f"writing {_UNIT_PATH} failed: {out[:200]}")
    _sudo("systemctl", "daemon-reload")
    rc, out = _sudo("systemctl", "enable", _UNIT)
    if rc != 0:
        raise SddcError(f"enabling {_UNIT} failed: {out[:200]}")
    click.secho(f"installed + enabled {_UNIT} (boot default: coder).", fg="green")


@gpu_boot.command("remove")
def gpu_boot_remove() -> None:
    """Disable + remove the boot unit (the box keeps its last GPU mode across reboot)."""
    _sudo("systemctl", "disable", _UNIT)
    _sudo("rm", "-f", str(_UNIT_PATH))
    _sudo("systemctl", "daemon-reload")
    click.secho(f"removed {_UNIT}.", fg="green")


@gpu_boot.command("status")
def gpu_boot_status() -> None:
    """Show whether the boot unit is installed + enabled."""
    rc, out = _sudo("systemctl", "is-enabled", _UNIT)
    click.echo(f"{_UNIT}: {out or 'not installed'}")
