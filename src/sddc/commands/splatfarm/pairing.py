"""sddc splatfarm pairing - print the coordinator's TLS fingerprint (a diagnostic).

The field hub is an OPEN network and the phone discovers the coordinator over mDNS
(`_splathaus._tcp`, fingerprint in the TXT record) - so there is **no QR and no
password in the normal flow**. This command stays as a thin diagnostic: it execs the
running pod's own `splatfarm pairing-qr` so the printed fingerprint is read from the
SAME persisted identity the coordinator serves with, and it can optionally render the
fingerprint as a QR for the rare case where mDNS discovery is unavailable and a phone
needs to pin the coordinator manually. It carries NO Wi-Fi secret (there isn't one)
and NO membership secret - the device's Ed25519 key (TOFU) is the credential.
"""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    _kubectl,
    _pod_name,
)
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError


@splatfarm.command(name="pairing")
@click.option(
    "--host",
    "hosts",
    multiple=True,
    required=True,
    help="Node LAN/AP address the phone dials (repeatable; e.g. 192.168.3.60 at home, "
    "10.42.0.1 for the GB10 AP). The NODE address, not the pod IP.",
)
@click.option(
    "--port",
    default=8443,
    show_default=True,
    type=int,
    help="Coordinator WS hostPort (lan.hostPort in the deploy values).",
)
@click.option(
    "--qr/--no-qr",
    "qr",
    default=False,
    show_default=True,
    help="Also render the fingerprint as an ASCII QR (manual-pin fallback; normally "
    "the phone discovers + pins via mDNS, so the QR is off by default).",
)
def pairing(hosts: tuple[str, ...], port: int, qr: bool) -> None:
    """Print the coordinator host(s)/port + pinned TLS fingerprint for the running pod.

    Diagnostic only: the field hub is open and the phone discovers + pins the
    coordinator automatically over mDNS, then authenticates with its device key (TOFU).
    Enroll/revoke a device with `enroll-device`.
    """
    pod = _pod_name()
    if not pod:
        raise SddcError(f"no running splatfarm pod in namespace {SPLATFARM_NAMESPACE} (run `sddc splatfarm up` first).")
    cmd = ["exec", "-n", SPLATFARM_NAMESPACE, pod, "--", "splatfarm", "pairing-qr"]
    for h in hosts:
        cmd += ["--host", h]
    cmd += ["--port", str(port), "--no-qr"]

    res = _kubectl(cmd, timeout=30)
    out = (res.stdout or res.stderr).strip()
    if res.returncode != 0:
        raise SddcError(f"pairing-qr failed: {out[:300]}")

    click.echo(out)
    if qr:
        _render_qr(out)


def _render_qr(payload: str) -> None:
    """Render the fingerprint payload as an ASCII QR (manual-pin fallback). Soft-fails to
    the JSON-only path if segno isn't importable."""
    try:
        import segno
    except ImportError:
        click.echo("(segno not importable - read the JSON payload above)")
        return
    segno.make(payload, error="m").terminal(compact=True)
