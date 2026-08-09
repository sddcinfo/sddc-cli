#!/usr/bin/env python3
"""Faithful root-level reproduction of the box-side admin-key SSH auth.

The loopback rehearsal runs sshd as the calling user with `StrictModes no`, so
it cannot reproduce a real-box "Permission denied (publickey)" caused by sshd's
StrictModes ownership/permission checks on a root-owned AuthorizedKeysFile for a
separate rsupport user. This runs sshd as root, StrictModes ON, with the real
rsupport user and the real ctl perms, and prints sshd's exact auth-log line on
failure - so the cause is read, not guessed.

Run: `sudo python scripts/remote_box_selftest.py` (it cleans up after itself).
"""

from __future__ import annotations

import os
import pwd
import socket
import subprocess
import sys
import time
from pathlib import Path

USER = "rsupport"
PORT = 2229


def _keygen(args: list[str]) -> None:
    subprocess.run(["ssh-keygen", *args], check=True, capture_output=True)


def _ensure_user() -> bool:
    try:
        pwd.getpwnam(USER)
        return False  # pre-existing, do not delete on cleanup
    except KeyError:
        subprocess.run(["useradd", "-r", "-m", "-s", "/bin/bash", USER], check=False)
        # useradd leaves the account LOCKED (`!`), which sshd (UsePAM no) refuses
        # even for pubkey auth. `*` = no password possible but NOT locked.
        subprocess.run(["usermod", "-p", "*", USER], check=False)
        return True


def main() -> int:
    if os.geteuid() != 0:
        print("must run as root (sudo)")
        return 2
    # NOT /tmp (world-writable -> StrictModes refuses) and NOT /run (noexec ->
    # the gate cannot exec). /opt is root:root 0755 + exec, mirroring the real
    # box's /etc/ssh/rs (perms) + /usr/local/lib/sddc (exec) path chains.
    base = Path("/opt/rs-box-selftest")
    if base.exists():
        subprocess.run(["rm", "-rf", str(base)], check=False)
    lib, ssh_dir, state, cfg_dir = base / "lib", base / "ssh-rs", base / "run", base / "etc-sddc"
    os.environ.update(
        SDDC_REMOTE_LIB_DIR=str(lib),
        SDDC_REMOTE_SSH_DIR=str(ssh_dir),
        SDDC_REMOTE_SSHD_CONFIG=str(base / "sshd_config.rsupport"),
        SDDC_REMOTE_CONFIG_DIR=str(cfg_dir),
        SDDC_REMOTE_STATE_DIR=str(state),
        SDDC_REMOTE_USER=USER,
        SDDC_REMOTE_SSHD_PORT=str(PORT),
        SDDC_REMOTE_TEST="1",  # ctl skips systemctl; still writes real files + perms
    )
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from sddc.remote import connector, ctl_impl, paths

    created_user = _ensure_user()
    paths.ensure_dirs()  # the REAL dir-creation path (umask-dependent perms)
    host_key = ssh_dir / "host_key"
    _keygen(["-t", "ed25519", "-f", str(host_key), "-N", "", "-C", "host"])
    host_key.chmod(0o600)
    admin_key = base / "admin"
    _keygen(["-t", "ed25519", "-f", str(admin_key), "-N", "", "-C", "admin"])
    (cfg_dir / "admin_pubkey").write_text(Path(str(admin_key) + ".pub").read_text())

    # The REAL rendered config (StrictModes defaults to YES - NOT relaxed).
    cfg = paths.SSHD_DROPIN
    # The gate runs as rsupport under sshd and must see the same isolated state +
    # TEST_MODE (on a real box there are no overrides, so this SetEnv is harness
    # only). Production uses sudo->root ctl against the default /run path.
    cfg.write_text(
        connector.render_sshd_config()
        + f"PidFile {base / 'sshd.pid'}\n"
        + f"SetEnv SDDC_REMOTE_STATE_DIR={state} SDDC_REMOTE_SSH_DIR={ssh_dir} "
        + f"SDDC_REMOTE_CONFIG_DIR={cfg_dir} SDDC_REMOTE_LIB_DIR={lib} "
        + f"SDDC_REMOTE_USER={USER} SDDC_REMOTE_TEST=1\n"
    )
    connector.install_engine()

    sshd = subprocess.Popen(["/usr/sbin/sshd", "-D", "-e", "-f", str(cfg)], stderr=subprocess.PIPE, text=True)
    try:
        _wait_port(PORT)
        pin = ctl_impl.enable()  # arms the admin key into authorized_keys (real perms)
        ak = paths.AUTHORIZED_KEYS
        st = ak.stat()
        d = ssh_dir.stat()
        print(f"authorized_keys: {oct(st.st_mode)[-4:]} owner={st.st_uid}:{st.st_gid} bytes={st.st_size}")
        print(f"ssh_dir:         {oct(d.st_mode)[-4:]} owner={d.st_uid}:{d.st_gid}")
        print(f"PIN={pin}")
        out = _ssh(PORT, admin_key, pin, "echo GATE_OK")
        if "GATE_OK" in out:
            print("RESULT: PASS - admin key accepted, gate ran the command")
            rc = 0
        else:
            print("RESULT: FAIL - publickey/gate rejected. ssh client output:")
            print(out.strip())
            time.sleep(0.3)
            # Drain sshd's auth log (the decisive line).
            sshd.terminate()
            try:
                _, err = sshd.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                sshd.kill()
                _, err = sshd.communicate()
            print("--- sshd auth log ---")
            print((err or "").strip())
            rc = 1
        return rc
    finally:
        if sshd.poll() is None:
            sshd.terminate()
            try:
                sshd.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sshd.kill()
        if created_user:
            subprocess.run(["userdel", "-r", USER], check=False, capture_output=True)
        subprocess.run(["rm", "-rf", str(base)], check=False)


def _wait_port(port: int, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise RuntimeError("sshd did not come up")


def _ssh(port, key, pin, command) -> str:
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
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            f"{USER}@127.0.0.1",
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
