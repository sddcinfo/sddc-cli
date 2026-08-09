"""Admin-side enrollment: idempotent Cloudflare reconcile + per-box bundle.

Runs on the admin box (holds the Global/scoped key + the host CA). For a service
tag it converges that box's Cloudflare resources and emits a sealed bundle (no
API token). Re-running reconciles drift.

Connect model (headless, no human login, no WARP): a self-hosted Access app over
SSH gated by a connect SERVICE TOKEN; the admin reaches it with
`cloudflared access ssh` (short-lived cert from the Cloudflare SSH CA). The box
runs a loopback cert-only sshd; the tunnel ingress maps the hostname to it. The
6-digit PIN gate is the real access control on top.

Cloudflare manager + ssh-keygen + DNS are injected so the orchestration
unit-tests without the network or a real CA.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths

HOST_CA_DIR = Path.home() / ".config" / "sddc" / "remote"
HOST_CA_KEY = HOST_CA_DIR / "host_ca"
HOST_CA_PUB = HOST_CA_DIR / "host_ca.pub"

DNS_ZONE = "sddc.info"
# SSH hostnames are ONE label under the zone apex: `<tag>-rs.sddc.info`. This is
# deliberate - Cloudflare Universal SSL covers `sddc.info` + `*.sddc.info`, and a
# wildcard matches only ONE label, so a two-label name like `<tag>.rs.sddc.info`
# has NO edge certificate and the edge refuses TLS (field failure 2026-06-12).
# The `-rs` suffix keeps the support marker while staying single-label + covered,
# and a wildcard (vs Total TLS per-host certs) keeps box tags out of public CT
# logs. Changing this needs a matching `RS_SUFFIX` in onboard_worker.js.
RS_SUFFIX = "-rs.sddc.info"
SUPPORT_USER = "rsupport"
CONNECT_TOKEN_NAME = "sddc-remote-connect"  # noqa: S105 - a token NAME (identifier), not a secret


def _run(cmd: list[str]) -> tuple[int, str, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def target_hostname(tag: str) -> str:
    return f"{tag.lower()}{RS_SUFFIX}"


@dataclass
class EnrollResult:
    tag: str
    hostname: str
    actions: list[str] = field(default_factory=list)
    bundle: dict[str, Any] | None = None

    def did(self, msg: str) -> None:
        self.actions.append(msg)


# ── host CA + per-box host cert (ssh-keygen, injectable) ──────────────────


def ensure_host_ca(run=_run) -> str:
    """Create the host CA keypair if absent. Returns the CA public key text."""
    HOST_CA_DIR.mkdir(parents=True, exist_ok=True)
    if not HOST_CA_KEY.exists():
        run(["ssh-keygen", "-t", "ed25519", "-f", str(HOST_CA_KEY), "-N", "", "-C", "sddc-remote-host-ca"])
    return HOST_CA_PUB.read_text().strip()


def issue_host_cert(tag: str, hostname: str, workdir: Path, run=_run) -> tuple[str, str]:
    """Generate a per-box host keypair and sign a host cert. Returns (key, cert)."""
    key = workdir / "host_key"
    run(["ssh-keygen", "-t", "ed25519", "-f", str(key), "-N", "", "-C", f"sddc-remote-{tag}"])
    run(
        [
            "ssh-keygen",
            "-s",
            str(HOST_CA_KEY),
            "-h",
            "-I",
            f"sddc-remote-{tag}",
            "-n",
            hostname,
            "-V",
            "+52w",
            str(key) + ".pub",
        ]
    )
    return key.read_text(), (workdir / "host_key-cert.pub").read_text()


# ── connect service token (shared, created once) ──────────────────────────


def ensure_connect_token(mgr: Any) -> tuple[str, dict[str, str] | None]:
    """Return (token_id, new_creds?). new_creds set only when freshly created."""
    existing = mgr.get_service_token_by_name(CONNECT_TOKEN_NAME)
    if existing:
        return existing.id, None
    created = mgr.create_service_token(CONNECT_TOKEN_NAME)
    return created.id, {
        "CF_ACCESS_CLIENT_ID": created.client_id,
        "CF_ACCESS_CLIENT_SECRET": created.client_secret or "",
    }


# ── Cloudflare reconcile ──────────────────────────────────────────────────


def enroll_box(
    tag: str,
    mgr: Any,
    *,
    connect_token_id: str,
    admin_pubkey: str,
    workdir: Path,
    run=_run,
    dns_create=None,
) -> EnrollResult:
    """Converge one box's Cloudflare resources + emit its bundle.

    ``dns_create(name, content)`` creates the Access-gated CNAME (injected;
    None skips DNS, e.g. in tests).
    """
    hostname = target_hostname(tag)
    res = EnrollResult(tag=tag, hostname=hostname)

    tname = f"sddc-support-{tag}"
    existing = mgr.get_tunnel_by_name(tname)
    if existing:
        tunnel_id = existing.id
        res.did(f"tunnel {tname} exists")
    else:
        t = mgr.create_tunnel(tname)
        tunnel_id = t.id
        res.did(f"tunnel {tname} created")
    token = mgr.get_tunnel_token(tunnel_id)
    mgr.set_tunnel_ingress(
        tunnel_id,
        [
            {"hostname": hostname, "service": f"ssh://localhost:{paths.SUPPORT_SSHD_PORT}"},
            {"service": "http_status:404"},
        ],
    )
    res.did("tunnel ingress -> ssh")

    if dns_create is not None:
        dns_create(hostname, f"{tunnel_id}.cfargotunnel.com")
        res.did(f"dns CNAME {hostname}")

    app_action = _ensure_ssh_app(mgr, tag, hostname, connect_token_id)
    res.did(f"access app {app_action}")

    ensure_host_ca(run)
    host_key, host_cert = issue_host_cert(tag, hostname, workdir, run)

    res.bundle = {
        "tunnel_token": token,
        "admin_pubkey": admin_pubkey.strip(),
        "host_key": host_key,
        "host_cert": host_cert,
        "hostname": hostname,
        "tunnel_id": tunnel_id,
    }
    return res


def _ensure_ssh_app(mgr, tag, hostname, connect_token_id) -> str:
    """Self-hosted Access app over SSH, gated by the connect service token."""
    name = f"sddc-remote-{tag}"
    existing = mgr.get_application_by_domain(hostname)
    if existing:
        return "exists"
    app = mgr.create_application(name, hostname, app_type="self_hosted", session_duration="1h")
    mgr.create_service_token_policy(app.id, "admin connect token", [connect_token_id])
    return "created"


def emit_bundle_json(result: EnrollResult) -> str:
    from .bundle import seal_bundle

    if not result.bundle:
        raise ValueError("enroll produced no bundle")
    return seal_bundle(result.bundle)


def deregister_box(mgr: Any, tag: str, *, dns_delete=None) -> list[str]:
    """Delete a box's Cloudflare resources (Access app + tunnel + DNS) so the tag
    is free to re-onboard. Needed when a box is wiped/decommissioned, since
    onboarding is write-once. Best-effort per resource. ``dns_delete(name)`` is
    injected (None skips DNS, e.g. in tests)."""
    hostname = target_hostname(tag)
    actions: list[str] = []
    app = mgr.get_application_by_domain(hostname)
    if app:
        mgr.delete_application(app.id)
        actions.append("access app deleted")
    tunnel = mgr.get_tunnel_by_name(f"sddc-support-{tag}")
    if tunnel:
        mgr.delete_tunnel(tunnel.id)
        actions.append(f"tunnel {tunnel.id} deleted")
    if dns_delete is not None:
        dns_delete(hostname)
        dns_delete(f"_sddc-host.{hostname}")
        actions.append("dns records deleted")
    return actions
