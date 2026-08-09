"""Helpers for ``systemctl --user`` unit lifecycle.

Factored from the ad-hoc patterns in commands/gb10_travel_router.py and
commands/gb10_ap.py so the GB10 admin console (its own long-lived unit) and the
console's durable job runner (transient ``systemd-run --user`` units) share one
implementation. Pure subprocess wrappers, no click.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_TIMEOUT_S = 15


def user_unit_dir() -> Path:
    """``~/.config/systemd/user`` (created if missing)."""
    d = Path.home() / ".config" / "systemd" / "user"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_path_env() -> str:
    """PATH for a user unit so ``sddc``/``meeting-scribe``/``kubectl`` resolve.

    The ``systemd --user`` default PATH is only the system bins; the operator
    tools live in ``~/.local/bin`` and the mise shims dir. Version-agnostic
    (uses the shims dir, not a pinned python version).
    """
    home = str(Path.home())
    return ":".join(
        [
            f"{home}/.local/bin",
            f"{home}/.local/share/mise/shims",
            "/usr/local/sbin",
            "/usr/local/bin",
            "/usr/sbin",
            "/usr/bin",
            "/sbin",
            "/bin",
        ]
    )


def sddc_bin() -> str:
    """Absolute path to the ``sddc`` console script (PATH, then ~/.local/bin)."""
    return shutil.which("sddc") or os.path.expanduser("~/.local/bin/sddc")


def systemctl(*args: str) -> tuple[int, str, str]:
    """Run ``systemctl --user <args>``; return (rc, stdout, stderr)."""
    proc = subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def write_unit(name: str, content: str) -> Path:
    """Atomically write a unit file under the user unit dir; return its path.

    ``name`` includes the suffix (e.g. ``sddc-gb10-admin.service``).
    """
    path = user_unit_dir() / name
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(content)
    os.replace(tmp, path)
    return path


def daemon_reload() -> tuple[int, str, str]:
    return systemctl("daemon-reload")


def enable_linger() -> tuple[int, str, str]:
    """``loginctl enable-linger`` so user units run before login / at boot.

    Tries unprivileged (polkit) first, then ``sudo -n``. Non-fatal: returns the
    last result so callers can warn without aborting an install.
    """
    user = os.environ.get("USER") or Path.home().name
    proc = subprocess.run(
        ["loginctl", "enable-linger", user],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    if proc.returncode == 0:
        return 0, proc.stdout.strip(), ""
    sudo = subprocess.run(
        ["sudo", "-n", "loginctl", "enable-linger", user],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    return sudo.returncode, sudo.stdout.strip(), sudo.stderr.strip()


def linger_enabled(user: str | None = None) -> bool:
    """True if ``loginctl`` reports lingering on (so user units run at boot)."""
    user = user or os.environ.get("USER") or Path.home().name
    proc = subprocess.run(
        ["loginctl", "show-user", user, "-p", "Linger"],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "Linger=yes"


def ensure_user_bus() -> bool:
    """Make ``systemctl --user`` usable on a headless/first-boot session.

    A fresh boot may have no user manager yet (``XDG_RUNTIME_DIR`` unset). Linger
    (enabled first by the caller) makes logind create ``/run/user/<uid>``; point
    ``XDG_RUNTIME_DIR`` at it so the subsequent ``systemctl --user`` calls reach
    the bus. Returns True if the runtime dir exists (the bus should be reachable).
    """
    runtime = Path(f"/run/user/{os.getuid()}")
    if not os.environ.get("XDG_RUNTIME_DIR") and runtime.exists():
        os.environ["XDG_RUNTIME_DIR"] = str(runtime)
    return runtime.exists()


def enable_now(unit: str) -> tuple[int, str, str]:
    return systemctl("enable", "--now", unit)


def disable_now(unit: str) -> tuple[int, str, str]:
    return systemctl("disable", "--now", unit)


def start(unit: str) -> tuple[int, str, str]:
    return systemctl("start", unit)


def stop(unit: str) -> tuple[int, str, str]:
    return systemctl("stop", unit)


def restart(unit: str) -> tuple[int, str, str]:
    return systemctl("restart", unit)


def status(unit: str) -> tuple[int, str, str]:
    return systemctl("status", unit)


def is_active(unit: str) -> bool:
    rc, out, _ = systemctl("is-active", unit)
    return rc == 0 and out == "active"


def show(unit: str, *properties: str) -> dict[str, str]:
    """``systemctl --user show -p <prop> ... <unit>`` parsed into a dict.

    Used by the job runner to read a transient unit's terminal result
    (``Result``, ``ExecMainStatus``, ``ActiveState``, ``SubState``).
    """
    args = ["show"]
    for p in properties:
        args += ["-p", p]
    args.append(unit)
    rc, out, _ = systemctl(*args)
    result: dict[str, str] = {}
    if rc != 0:
        return result
    for line in out.splitlines():
        key, _, value = line.partition("=")
        if key:
            result[key.strip()] = value.strip()
    return result


def journal(unit: str, *, lines: int = 200, follow: bool = False) -> list[str]:
    """``journalctl --user -u <unit>``; return recent log lines (no follow here).

    For live following, callers stream the subprocess directly; this is the
    bounded snapshot used for status panels + final job logs.
    """
    args = ["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"]
    if follow:
        args.append("-f")
    proc = subprocess.run(args, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False)
    return proc.stdout.splitlines()
