"""Box-side artifacts: isolated support sshd, connector unit, sudoers, helpers.

Renders the static system files (sshd drop-in, systemd units, sudoers) and
installs the stdlib-only ctl/gate engine into /usr/local/lib/sddc so it does not
depend on the repos/ checkout (survives a re-bootstrap). Render functions are
pure (return strings) so they unit-test without touching the real filesystem.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

from . import paths

# The support sshd is isolated: loopback-only, cert-only (no password, no
# authorized_keys fallback), one user, ForceCommand the PIN gate. Reachable only
# by the local cloudflared connector; the host's main sshd is untouched.
SSHD_CONFIG_TEMPLATE = """\
# Managed by `sddc remote box-setup`. Isolated remote-support sshd.
ListenAddress {listen}:{port}
HostKey {host_key}
{host_cert_line}PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile {authorized_keys}
AllowUsers {user}
ForceCommand {gate}
X11Forwarding no
AllowAgentForwarding no
AllowTcpForwarding no
PermitTunnel no
PermitTTY yes
"""

SUPPORT_SSHD_UNIT_TEMPLATE = """\
[Unit]
Description=SDDC remote-support sshd (loopback, cert-only, PIN-gated)
After=network.target
StartLimitIntervalSec=120
StartLimitBurst=10

[Service]
Type=simple
# sshd refuses to start without its privilege-separation directory. The main
# ssh.service normally creates /run/sshd, but this standalone unit must not
# assume that service exists or ever ran (field failure 2026-06-12: fresh
# customer box, ssh.service never started, 26-restart crashloop on "Missing
# privilege separation directory").
RuntimeDirectory=sshd
RuntimeDirectoryMode=0755
# Self-heal the two other classic "sshd silently won't start" causes before the
# daemon launches: (1) a host key whose mode drifted off 0600 (sshd refuses a
# group/world-readable key) - chmod is tolerant (`-`) so a missing key doesn't
# block the clearer error below; (2) a malformed config - validate it so a
# syntax error surfaces as ONE journal line instead of a restart-limit crashloop.
ExecStartPre=-/bin/chmod 600 {host_key}
ExecStartPre=/usr/sbin/sshd -t -f {sshd_config}
ExecStart=/usr/sbin/sshd -D -e -f {sshd_config}
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""

# The cloudflared connector. Normally STOPPED (disabled): off means no inbound
# presence, so support can never be started remotely (only the local panel
# starts it). Token is read from a root-owned file, not embedded in the unit.
# The loopback metrics listener exists so `enable` can poll /ready and prove
# the tunnel registered with the edge before the PIN is shown.
CONNECTOR_UNIT_TEMPLATE = """\
[Unit]
Description=SDDC remote-support cloudflared connector (on-demand)
After=network-online.target sddc-remote-sshd.service
Wants=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=10

[Service]
Type=simple
# Refuse to launch with an empty or missing tunnel token: cloudflared would
# exit and crashloop on a bad token, burning the StartLimit. A re-bootstrap
# re-fetches the token (signed recovery) and heals this, so failing the
# precondition cleanly is better than a cryptic restart loop.
ExecStartPre=/usr/bin/test -s {token_file}
# --protocol http2 --edge-ip-version 4: dial the edge over HTTP/2 (TCP), not the
# default QUIC. When wgcf WARP egress is up, the connector's outbound rides the
# WireGuard tunnel, and QUIC/UDP over that tunnel is flaky (IPv6 edges time out,
# cloudflared's own precheck reports UDP QUIC fail / TCP HTTP2 pass). HTTP/2 over
# IPv4 registers cleanly through wgcf. Harmless when WARP is off. Validated
# 2026-06-30. This is the complete WARP/remote-support coexistence fix (no interlock).
ExecStart=/usr/bin/cloudflared --no-autoupdate tunnel --protocol http2 --edge-ip-version 4 --metrics {metrics} run --token-file {token_file}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

# Narrow, ALWAYS-present sudo: the console user may arm/disarm/inspect; rsupport
# may ONLY ask to verify a PIN (PIN arrives on stdin, never argv). Nothing here
# yields a shell or root. The full-sudo grant a support engineer needs to fix the
# box (read DMI, drive k3s/helm, restart services) is deliberately NOT here: it
# lives in a SEPARATE drop-in (paths.SESSION_SUDOERS) that the root-owned ctl
# writes on `enable` (validated by visudo) and removes on disable/teardown, so the
# grant follows the session lifetime instead of sitting on disk permanently.
# Keeping the grant out of this bootstrap-written file is also what makes the grant
# robust: it no longer depends on a bootstrap-time write that can be skipped or
# fail; every `enable` (root, via the console rule above) re-establishes it.
SUDOERS_TEMPLATE = """\
# Managed by `sddc remote box-setup`.
{console_user} ALL=(root) NOPASSWD: {ctl} enable, {ctl} enable *, {ctl} disable, {ctl} status, {ctl} audit, {ctl} audit *
{user} ALL=(root) NOPASSWD: {ctl} verify-pin, {ctl} verify-pin *
"""

_IMPL_FILES = ("paths.py", "audit.py", "ctl_impl.py", "gate_impl.py")
_PKG_NAME = "sddc_remote"


def render_sshd_config(listen_addr: str = "127.0.0.1", with_cert: bool | None = None) -> str:
    # Loopback-only; the local cloudflared connector ingress reaches it. Plain
    # pubkey auth (admin key, armed on enable) + the ForceCommand PIN gate. The
    # HostCertificate line is emitted ONLY when a CA-signed host cert is present
    # (the manual `sddc remote enroll` path); a self-onboarded box has a plain
    # host key the admin pins, so it runs HostKey only.
    if with_cert is None:
        with_cert = paths.HOST_CERT.exists()
    host_cert_line = f"HostCertificate {paths.HOST_CERT}\n" if with_cert else ""
    return SSHD_CONFIG_TEMPLATE.format(
        listen=listen_addr,
        port=paths.SUPPORT_SSHD_PORT,
        host_key=paths.HOST_KEY,
        host_cert_line=host_cert_line,
        authorized_keys=paths.AUTHORIZED_KEYS,
        user=paths.RSUPPORT_USER,
        gate=paths.GATE_BIN,
    )


def render_support_sshd_unit() -> str:
    return SUPPORT_SSHD_UNIT_TEMPLATE.format(sshd_config=paths.SSHD_DROPIN, host_key=paths.HOST_KEY)


def render_connector_unit() -> str:
    return CONNECTOR_UNIT_TEMPLATE.format(token_file=paths.TUNNEL_TOKEN_FILE, metrics=paths.CONNECTOR_METRICS_ADDR)


def render_sudoers(console_user: str) -> str:
    return SUDOERS_TEMPLATE.format(console_user=console_user, user=paths.RSUPPORT_USER, ctl=paths.CTL_BIN)


def _managed_interpreter() -> str:
    """Absolute path to the managed interpreter that is running this install.

    Resolved through any venv symlink (``realpath``) down to the stable mise
    base install. On the appliance that base is root-owned and world-readable
    (the recovery interpreter under ``/opt``), so both the root-run ctl and the
    rsupport-run gate can exec it, and it survives a repo re-clone.
    """
    return os.path.realpath(sys.executable)


def _launcher(module: str) -> str:
    """A tiny stdlib launcher that runs the copied engine package by abs path.

    The shebang pins the managed interpreter that performed the install, NEVER
    ``/usr/bin/env python3``: the appliance's system python is 3.12 and rejects
    the engine's 3.14-only syntax, and appliance code must never run under the
    system interpreter. ``install_engine`` always runs under the managed 3.14
    venv, so its resolved interpreter is the correct one to bake in.
    """
    return (
        f"#!{_managed_interpreter()}\n"
        "import sys\n"
        f"sys.path.insert(0, {str(paths.LIB_DIR)!r})\n"
        f"from {_PKG_NAME} import {module} as m\n"
        "raise SystemExit(m.main())\n"
    )


def install_engine(dest_lib: Path | None = None) -> Path:
    """Copy the stdlib ctl/gate engine + launchers into /usr/local/lib/sddc.

    Returns the package dir. Self-contained (no repos/ dependency) so a
    re-bootstrap that re-clones sddc-cli leaves the running lifeline intact.
    """
    lib = dest_lib or paths.LIB_DIR
    pkg = lib / _PKG_NAME
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("")
    src = Path(__file__).parent
    for name in _IMPL_FILES:
        shutil.copy2(src / name, pkg / name)
    for launcher_name, module in (("sddc-remote-ctl", "ctl_impl"), ("sddc-remote-gate", "gate_impl")):
        p = lib / launcher_name
        p.write_text(_launcher(module))
        p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return pkg
