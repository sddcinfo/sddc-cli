#!/usr/bin/env python3
"""Local end-to-end rehearsal of the remote-support box mechanism (no Cloudflare).

Stands up a real loopback sshd with the rendered config + the ForceCommand PIN
gate, then connects with the admin's plain SSH key and proves:

  - the isolated sshd authenticates the admin key armed into authorized_keys,
  - the ForceCommand gate intercepts the session,
  - the correct PIN runs the command; a wrong PIN is denied,
  - exhausting attempts tears the session down (fail-closed),
  - strict host-key checking passes via our host CA.

The Cloudflare tunnel + Access edge are out of scope here (this is the box-side
code path); the real connect adds `cloudflared access ssh` + the connect token.
Run on-box: `python scripts/remote_loopback_rehearsal.py`.
"""

from __future__ import annotations

import getpass
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _keygen(args: list[str]) -> None:
    subprocess.run(["ssh-keygen", *args], check=True, capture_output=True)


def main() -> int:
    user = getpass.getuser()
    port = _free_port()
    tmp = Path(tempfile.mkdtemp(prefix="sddc-remote-rehearsal-"))
    lib = tmp / "lib"
    ssh_dir = tmp / "ssh-rs"
    state = tmp / "run"
    cfg_dir = tmp / "etc-sddc"
    for d in (lib, ssh_dir, state, cfg_dir):
        d.mkdir(parents=True, exist_ok=True)
    host_ca = tmp / "host_ca"

    # Env BEFORE importing the package so paths.* pick the tmp locations.
    os.environ.update(
        SDDC_REMOTE_LIB_DIR=str(lib),
        SDDC_REMOTE_SSH_DIR=str(ssh_dir),
        SDDC_REMOTE_SSHD_CONFIG=str(tmp / "sshd_config.rsupport"),
        SDDC_REMOTE_CONFIG_DIR=str(cfg_dir),
        SDDC_REMOTE_STATE_DIR=str(state),
        SDDC_REMOTE_USER=user,
        SDDC_REMOTE_SSHD_PORT=str(port),
        SDDC_REMOTE_TEST="1",
    )
    repo_src = Path(__file__).resolve().parent.parent / "src"
    sys.path.insert(0, str(repo_src))
    from sddc.remote import connector, ctl_impl, paths

    # Host CA + host cert (strict host-key) + admin plain keypair (no CA).
    _keygen(["-t", "ed25519", "-f", str(host_ca), "-N", "", "-C", "test-host-ca"])
    host_key = ssh_dir / "host_key"
    _keygen(["-t", "ed25519", "-f", str(host_key), "-N", "", "-C", "host"])
    _keygen(["-s", str(host_ca), "-h", "-I", "host", "-n", "127.0.0.1", str(host_key) + ".pub"])
    admin_key = tmp / "admin"
    _keygen(["-t", "ed25519", "-f", str(admin_key), "-N", "", "-C", "admin"])
    # The admin pubkey the box authorizes (ctl arms it into authorized_keys on enable).
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "admin_pubkey").write_text(Path(str(admin_key) + ".pub").read_text())

    # Render the real sshd config; relax StrictModes for a non-root sshd in tmp.
    cfg = paths.SSHD_DROPIN
    cfg.write_text(
        connector.render_sshd_config()
        + "StrictModes no\n"
        + "PidFile "
        + str(tmp / "sshd.pid")
        + "\n"
        + f"SetEnv SDDC_REMOTE_STATE_DIR={state} SDDC_REMOTE_SSH_DIR={ssh_dir} "
        + f"SDDC_REMOTE_CONFIG_DIR={cfg_dir} SDDC_REMOTE_LIB_DIR={lib} "
        + f"SDDC_REMOTE_USER={user} SDDC_REMOTE_TEST=1\n"
    )
    host_key.chmod(0o600)
    connector.install_engine()  # copies stdlib engine + launchers into tmp/lib

    known = tmp / "known_hosts"
    known.write_text(f"@cert-authority [127.0.0.1]:{port} {Path(str(host_ca) + '.pub').read_text().strip()}\n")

    sshd = subprocess.Popen(
        ["/usr/sbin/sshd", "-D", "-e", "-f", str(cfg)],
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_port(port)
        pin = ctl_impl.enable()  # arms the admin key into authorized_keys
        print(f"[rehearsal] session enabled, PIN={pin}")

        ok = _ssh(port, user, admin_key, known, pin, "echo GATE_OK")
        assert "GATE_OK" in ok, f"correct PIN should run the command, got: {ok!r}"
        print("[rehearsal] correct PIN -> shell ran  ✓")

        bad = _ssh(port, user, admin_key, known, "0000" if pin != "0000" else "1111", "echo NOPE")
        assert "GATE_OK" not in bad and "NOPE" not in bad, "wrong PIN must be denied"
        print("[rehearsal] wrong PIN -> denied  ✓")

        for _ in range(ctl_impl.DEFAULT_MAX_ATTEMPTS):
            _ssh(port, user, admin_key, known, "0000" if pin != "0000" else "1111", "echo X")
        assert ctl_impl.status().get("active") is False, "exhausted attempts must tear down"
        print("[rehearsal] attempt exhaustion -> fail-closed teardown  ✓")

        print("\n[rehearsal] PASS: box-side key auth + PIN gate + fail-closed all verified.")
        return 0
    finally:
        sshd.terminate()
        try:
            sshd.wait(timeout=5)
        except subprocess.TimeoutExpired:
            sshd.kill()


def _wait_port(port: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise RuntimeError("sshd did not come up")


def _ssh(port, user, key, known, pin, command) -> str:
    proc = subprocess.run(
        [
            "ssh",
            "-p",
            str(port),
            "-i",
            str(key),
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            f"UserKnownHostsFile={known}",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            f"{user}@127.0.0.1",
            command,
        ],
        input=pin + "\n",
        text=True,
        capture_output=True,
        timeout=20,
    )
    return (proc.stdout or "") + (proc.stderr or "")


if __name__ == "__main__":
    raise SystemExit(main())
