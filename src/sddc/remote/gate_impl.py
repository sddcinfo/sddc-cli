"""sddc-remote-gate: the ForceCommand PIN gate (stdlib only, runs as rsupport).

Wired as ``ForceCommand`` for the rsupport user on the isolated support sshd.
A valid short-lived cert (Access + WARP) gets the admin only as far as this
prompt; the correct out-of-band 6-digit PIN is what execs the shell.

The PIN is read from the SSH channel (stdin / the PTY), NEVER from argv, so it
cannot leak via /proc/<pid>/cmdline or process listings. Verification is
delegated to the root-owned ctl over a narrow sudo rule, which does the
constant-time compare + attempt accounting + fail-closed teardown.
"""

from __future__ import annotations

import os
import pwd
import subprocess
import sys

from . import paths


def _verify(pin: str, command: str | None = None) -> bool:
    """Ask the root ctl to verify the PIN (PIN on stdin, never argv).

    The requested command (SSH_ORIGINAL_COMMAND) is handed to the ctl as a single
    ``--command=<cmd>`` argv token so the root side can record it in the audit
    trail. It must NOT go on stdin (stdin is inherited by the executed command);
    it is not a secret (it is about to run). The ctl sanitizes it before logging.
    """
    if paths.TEST_MODE:
        from . import ctl_impl

        return ctl_impl.verify_pin(pin, command=command)
    argv = ["sudo", "-n", str(paths.CTL_BIN), "verify-pin"]
    if command is not None:
        argv.append(f"--command={command}")
    proc = subprocess.run(argv, input=pin + "\n", text=True, capture_output=True)
    return proc.returncode == 0


def _read_pin() -> str:
    if sys.stdin.isatty():
        sys.stderr.write("PIN: ")
        sys.stderr.flush()
    line = sys.stdin.readline()
    return line.strip()


def _exec_shell() -> None:
    """Replace the gate with the user's login shell (honoring a requested command)."""
    try:
        shell = pwd.getpwuid(os.getuid()).pw_shell or "/bin/bash"
    except KeyError:
        shell = "/bin/bash"
    orig = os.environ.get("SSH_ORIGINAL_COMMAND")
    if orig:
        os.execv(shell, [shell, "-c", orig])
    else:
        # leading "-" => login shell
        os.execv(shell, ["-" + os.path.basename(shell)])


def main(argv: list[str] | None = None) -> int:
    pin = _read_pin()
    if not pin:
        sys.stderr.write("no PIN provided\n")
        return 1
    # The command this session will run (empty for an interactive login shell),
    # recorded by the ctl on a successful PIN. Sent as an argv token, never stdin.
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if not _verify(pin, command):
        sys.stderr.write("remote support: PIN rejected or session not active\n")
        return 1
    _exec_shell()  # never returns on success
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
