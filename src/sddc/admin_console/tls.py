"""TLS for the admin console listener.

The console binds ``0.0.0.0:4443``, so it answers on every IP the box has: the
WiFi AP (``10.42.0.1``), the wired LAN (e.g. ``192.168.1.168``), and loopback.

Cert resolution prefers SHARING meeting-scribe's leaf (so :443 and :4443 present
the SAME fingerprint, no second trust prompt): if a valid cert exists at
``<MEETING_SCRIBE_REPO_ROOT>/meetingscribe/certs/{cert,key}.pem`` it is used as
is. Only when that shared cert is absent or expired does the console self-mint a
fast fallback leaf (covering the AP IP, the stable host IPs, and loopback) so
:4443 is never blocked at boot. Once meeting-scribe writes the shared cert, the
watchdog adopts it via an explicit fast restart (uvicorn has no in-process TLS
hot-swap). The console is reached over the AP / wired LAN only (the firewall
drops :4443 on the WiFi uplink), so the self-signed fallback is appropriate.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
from pathlib import Path

from sddc.admin_console.auth import console_dir

AP_IP = "10.42.0.1"

# Where meeting-scribe writes its (canonical, shared) leaf. The appliance clones
# the public repos under /data/repos; MEETING_SCRIBE_REPO_ROOT overrides the
# parent dir (matches the sibling-repo resolver convention in the rest of sddc).
_DEFAULT_REPO_ROOT = "/data/repos"


def shared_cert_paths() -> tuple[Path, Path]:
    """The meeting-scribe shared leaf (cert, key), which :4443 prefers to load."""
    root = os.environ.get("MEETING_SCRIBE_REPO_ROOT", _DEFAULT_REPO_ROOT)
    base = Path(root) / "meetingscribe" / "certs"
    return base / "cert.pem", base / "key.pem"


# Interfaces whose IPs churn (k3s pod/CNI, WARP, docker, bridges, VPN tunnels).
# Their addresses are never used to reach :4443, but including them in the cert
# SANs made the cert regenerate on every pod/WARP change. Exclude them so the SAN
# set is stable (the cert only regenerates when a real LAN/AP/WAN IP changes).
_TRANSIENT_IFACE = re.compile(r"^(wgcf|cni\d|flannel|docker|cali|veth|cilium|kube|tailscale|tun\d|br-|virbr)")


def cert_paths() -> tuple[Path, Path]:
    d = console_dir()
    return d / "cert.pem", d / "key.pem"


def host_ips() -> list[str]:
    """STABLE IPv4 addresses the box answers on for :4443 (so the cert SANs cover
    each), excluding transient interfaces (CNI/pod, WARP, docker, ...) whose IPs
    churn and would pointlessly regenerate the cert. AP IP + loopback always
    included. Order-stable + de-duplicated.
    """
    ips: list[str] = []
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, timeout=5, check=False)
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                parts = line.split()
                # each line reads: <idx>: <iface> inet <addr>/<prefix> ...
                if len(parts) >= 4 and parts[2] == "inet" and not _TRANSIENT_IFACE.match(parts[1]):
                    ip = parts[3].split("/")[0]
                    if ip and ip != "127.0.0.1":
                        ips.append(ip)
    except OSError, subprocess.SubprocessError:
        pass
    for fixed in (AP_IP, "127.0.0.1"):
        if fixed not in ips:
            ips.append(fixed)
    seen: set[str] = set()
    return [ip for ip in ips if ip and not (ip in seen or seen.add(ip))]


def _valid(cert: Path) -> bool:
    """True if the cert exists and is not within a day of expiring."""
    if not cert.exists():
        return False
    try:
        out = subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-checkend", "86400", "-noout"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return out.returncode == 0


def cert_fingerprint(cert: Path) -> str | None:
    """SHA-256 fingerprint of a leaf, or None if unreadable. Used by the watchdog
    to tell whether :4443 is still serving the fallback or the shared cert."""
    if not cert.exists():
        return None
    try:
        out = subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if out.returncode != 0:
        return None
    _, _, value = out.stdout.strip().partition("=")
    return value or None


def _fingerprint_from_der(der: bytes) -> str:
    """SHA-256 of a DER cert, formatted like openssl (uppercase, colon-separated)
    so it compares equal to :func:`cert_fingerprint`."""
    import hashlib

    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def served_cert_fingerprint(host: str = "127.0.0.1", port: int = 4443) -> str | None:
    """SHA-256 fingerprint of the leaf actually presented on the :4443 socket.

    Formatted like openssl (uppercase, colon-separated) so it compares equal to
    :func:`cert_fingerprint`. Returns None on any connect/TLS/timeout failure.

    The watchdog compares THIS (what is really being served) against the shared
    leaf, never the on-disk fallback file. That way a stale fallback leaf left on
    disk can never on its own trigger an adopt-restart, which is what made the
    console flap ~every 70s.
    """
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=5) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                der = ssock.getpeercert(binary_form=True)
    except OSError, ssl.SSLError:
        return None
    if not der:
        return None
    return _fingerprint_from_der(der)


def drop_fallback_leaf() -> None:
    """Remove the self-minted fallback cert+key.

    Called once the shared meeting-scribe leaf is adopted so the on-disk state
    matches what is served (no stale fallback for the watchdog to trip on).
    Best-effort and idempotent: never raises if the files are absent or the unlink
    is denied.
    """
    cert, key = cert_paths()
    for p in (cert, key):
        try:
            p.unlink()
        except FileNotFoundError, OSError:
            pass


def shared_cert_available() -> bool:
    """True when a valid, READABLE meeting-scribe shared leaf is on disk.

    Readability is part of the contract, not an afterthought: meeting-scribe
    minted key.pem 0600 as delladmin (2026-07-08) and a console running as a
    different user then died at uvicorn's load_cert_chain with PermissionError,
    leaving :4443 down behind the start rate limit. An unreadable key must read
    as "no shared leaf" everywhere (here for the watchdog's adopt decision, and
    in ensure_certs for the listener), so the console falls back to its
    self-minted leaf instead of crashing or flap-restarting to adopt a key it
    can never open.
    """
    scert, skey = shared_cert_paths()
    return scert.exists() and skey.exists() and os.access(scert, os.R_OK) and os.access(skey, os.R_OK) and _valid(scert)


def ensure_certs() -> tuple[Path, Path]:
    """Return (cert, key) for the :4443 listener.

    Prefer meeting-scribe's SHARED leaf when it is present and valid, so :443 and
    :4443 present the same fingerprint (one trust prompt). Otherwise self-mint a
    fast fallback leaf and reuse it; only regenerate the fallback when it is
    missing or (near) expired.

    The fallback is deliberately NOT regenerated when the host's IP set changes:
    it is self-signed (trust-on-first-use), so re-minting it every time an
    interface comes or goes just spams the operator with new-cert warnings for no
    security gain. Delete cert.pem to force a regen.

    Raises RuntimeError if openssl is unavailable when a fallback must be minted.
    """
    # Prefer the shared meeting-scribe leaf when it is valid AND readable: same
    # fingerprint on :443 and :4443. shared_cert_available() also checks read
    # access, because a 0600 key owned by another user passes exists() and then
    # kills uvicorn with PermissionError after the bind.
    if shared_cert_available():
        # Adopting the shared leaf: drop any self-minted fallback so the on-disk
        # state matches what is served. Without this the watchdog keeps seeing a
        # stale fallback file and restarts the console every cycle.
        drop_fallback_leaf()
        return shared_cert_paths()

    cert, key = cert_paths()
    if cert.exists() and key.exists() and _valid(cert):
        return cert, key
    ips = host_ips()

    import shutil

    if shutil.which("openssl") is None:
        raise RuntimeError("openssl not on PATH; cannot mint admin-console TLS certs")

    cert.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    hostname = socket.gethostname() or "gb10-admin"
    san = "subjectAltName=" + ",".join([*(f"IP:{ip}" for ip in ips), f"DNS:{hostname}", "DNS:localhost"])
    cmd = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(cert),
        "-days",
        "365",
        "-subj",
        "/CN=gb10-admin",
        "-addext",
        san,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"openssl cert generation failed: {proc.stderr[:300]}")
    key.chmod(0o600)
    return cert, key
