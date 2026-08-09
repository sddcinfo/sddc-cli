"""Stable system locations for the remote-support box side.

Everything here lives OUTSIDE the repos/ checkout so a re-clone / re-install of
sddc-cli during a re-bootstrap never disturbs a running support session
(plan guarded-tunneling-falcon, "survives re-bootstrapping"). Ephemeral session
state is tmpfs (/run); durable material is /etc; executables are /usr/local.

All locations honor env overrides so the logic is unit-testable off-box.
"""

from __future__ import annotations

import os
from pathlib import Path

# Executables (copied here at box-setup; stdlib-only, no repo dependency).
LIB_DIR = Path(os.environ.get("SDDC_REMOTE_LIB_DIR", "/usr/local/lib/sddc"))
GATE_BIN = LIB_DIR / "sddc-remote-gate"
CTL_BIN = LIB_DIR / "sddc-remote-ctl"

# Durable, root-owned material (host cert/key, CA, tunnel token, sshd drop-in).
SSH_RS_DIR = Path(os.environ.get("SDDC_REMOTE_SSH_DIR", "/etc/ssh/rs"))
# The admin pubkey is armed into authorized_keys on enable, cleared on disable.
AUTHORIZED_KEYS = SSH_RS_DIR / "authorized_keys"  # empty when disabled
HOST_KEY = SSH_RS_DIR / "host_key"
HOST_CERT = SSH_RS_DIR / "host_key-cert.pub"
SSHD_DROPIN = Path(os.environ.get("SDDC_REMOTE_SSHD_CONFIG", "/etc/ssh/sshd_config.rsupport"))
# The session-scoped full-sudo grant for the support account. The root ctl writes
# this drop-in on enable (validated by visudo) and removes it on teardown, so the
# grant exists ONLY while a session is live, never permanently on disk.
SESSION_SUDOERS = Path(os.environ.get("SDDC_REMOTE_SESSION_SUDOERS", "/etc/sudoers.d/sddc-remote-session"))

CONFIG_DIR = Path(os.environ.get("SDDC_REMOTE_CONFIG_DIR", "/etc/sddc/remote"))
ROLE_FILE = CONFIG_DIR / "role"  # "admin" or "support"
TUNNEL_TOKEN_FILE = CONFIG_DIR / "tunnel-token"  # box-specific connector token
ADMIN_PUBKEY = CONFIG_DIR / "admin_pubkey"  # the admin's SSH pubkey (armed on enable)
ENROLL_META = CONFIG_DIR / "enroll.json"  # tunnel id, hostname
PENDING_BUNDLE = CONFIG_DIR / "pending-bundle.json"  # admin-provided bundle to consume

# Ephemeral session state (tmpfs, root-owned 0600). Wiped on disable / reboot.
STATE_DIR = Path(os.environ.get("SDDC_REMOTE_STATE_DIR", "/run/sddc-remote"))
SESSION_FILE = STATE_DIR / "session.json"
LOCK_FILE = STATE_DIR / "ctl.lock"

# Append-only audit trail of session events (no PINs, no tokens). The primary
# location assumes the root-owned ctl; audit.py falls back beside the durable
# config dir (CONFIG_DIR / "audit.log") when /var/log is not writable.
AUDIT_LOG = Path(os.environ.get("SDDC_REMOTE_AUDIT_LOG", "/var/log/sddc-remote-audit.log"))

# systemd + identity.
CONNECTOR_UNIT = os.environ.get("SDDC_REMOTE_CONNECTOR_UNIT", "sddc-remote-connector.service")
SUPPORT_SSHD_UNIT = os.environ.get("SDDC_REMOTE_SSHD_UNIT", "sddc-remote-sshd.service")
RSUPPORT_USER = os.environ.get("SDDC_REMOTE_USER", "rsupport")
SUPPORT_SSHD_PORT = int(os.environ.get("SDDC_REMOTE_SSHD_PORT", "2222"))

# cloudflared metrics endpoint (loopback). `enable` polls its /ready route to
# prove the tunnel actually registered with the edge BEFORE showing the PIN.
CONNECTOR_METRICS_ADDR = os.environ.get("SDDC_REMOTE_METRICS_ADDR", "127.0.0.1:20241")

# Test mode: skip privileged systemd / cgroup actions, just record intent.
TEST_MODE = os.environ.get("SDDC_REMOTE_TEST") == "1"


def ensure_dirs() -> None:
    """Create the state + config dirs with tight perms (idempotent)."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        STATE_DIR.chmod(0o700)
    except PermissionError:
        pass
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SSH_RS_DIR.mkdir(parents=True, exist_ok=True)


def is_enrolled() -> bool:
    """True when this box holds the full registration material a session needs:
    its tunnel token, enrollment metadata, SSH host key, and the support
    contact's public key. Anything less is a half state that bootstrap heals."""
    needed = (TUNNEL_TOKEN_FILE, ENROLL_META, HOST_KEY, ADMIN_PUBKEY)
    try:
        return all(p.exists() for p in needed)
    except OSError:
        return False
