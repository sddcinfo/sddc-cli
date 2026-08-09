"""GB10 SSH primitives - stable tool-layer surface used by both the
sddc.commands.gb10 Click commands and (later) blueprint plugins under
sddc.blueprint.plugins.hardware_gb10.

Plugins must not import sddc.commands.* (Click-shaped). All primitives
live here.
"""

import subprocess

from sddc.output import SddcError

SSH_OPTS = [
    "-o",
    "StrictHostKeyChecking=no",
    "-o",
    "UserKnownHostsFile=/dev/null",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "LogLevel=ERROR",
]


def ssh_args(host: str, user: str, key: str) -> list[str]:
    """Build the ssh command prefix for `host` as `user` using `key`."""
    return ["ssh", *SSH_OPTS, "-i", key, f"{user}@{host}"]


def run_remote(
    host: str,
    user: str,
    key: str,
    cmd: str,
    *,
    check: bool = True,
    timeout: int = 300,
) -> tuple[int, str, str]:
    """Run `cmd` on the remote host. Returns (returncode, stdout, stderr).

    Raises SddcError on non-zero rc when check=True.
    """
    full_cmd = [*ssh_args(host, user, key), cmd]
    result = subprocess.run(full_cmd, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise SddcError(
            f"Remote command failed (rc={result.returncode}):\n  cmd: {cmd}\n  stderr: {result.stderr.strip()}"
        )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def scp_to(host: str, user: str, key: str, local_path: str, remote_path: str) -> None:
    """SCP `local_path` to `host:remote_path`. Raises SddcError on failure."""
    cmd = ["scp", *SSH_OPTS, "-i", key, local_path, f"{user}@{host}:{remote_path}"]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise SddcError(f"SCP failed: {result.stderr.strip()}")


def run_local(cmd: str, *, check: bool = True, timeout: int = 300) -> tuple[int, str, str]:
    """Run `cmd` on THIS machine via bash. Mirrors run_remote's return shape.

    Uses `bash -c` so the same shell-string commands the SSH path sends
    (with `~`, `&&`, pipes) execute identically when run locally.
    """
    result = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise SddcError(
            f"Local command failed (rc={result.returncode}):\n  cmd: {cmd}\n  stderr: {result.stderr.strip()}"
        )
    return result.returncode, result.stdout.strip(), result.stderr.strip()


def copy_local(local_path: str, dest_path: str) -> None:
    """Copy `local_path` → `dest_path` on THIS machine (mkdir -p parent, expand ~)."""
    import os
    import shutil

    src = os.path.expanduser(local_path)
    dst = os.path.expanduser(dest_path)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    try:
        shutil.copy2(src, dst)
    except OSError as e:
        raise SddcError(f"Local copy failed: {e}")
