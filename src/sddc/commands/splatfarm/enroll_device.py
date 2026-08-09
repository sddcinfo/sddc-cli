"""sddc splatfarm enroll-device - trust/revoke a device key in the pod TrustStore."""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    _kubectl,
    _pod_name,
)
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError


@splatfarm.command(name="enroll-device")
@click.option("--pubkey", required=True, help="Device Ed25519 public key (base64url).")
@click.option("--device-id", default="", help="Device id recorded with the key.")
@click.option("--label", default="", help="Friendly label for the device.")
@click.option("--revoke", is_flag=True, help="Revoke (denylist) instead of trusting.")
def enroll_device(pubkey: str, device_id: str, label: str, revoke: bool) -> None:
    """Trust or revoke a device key in the running pod's persistent TrustStore.

    Execs the pod's own `splatfarm enroll` verb so the write goes through the
    same TrustStore code the coordinator authenticates against - the cached
    allow/deny list the offline-revocation story relies on. A revoked key is
    denied even with no uplink; re-trusting a revoked key is refused.
    """
    pod = _pod_name()
    if not pod:
        raise SddcError(f"no running splatfarm pod in namespace {SPLATFARM_NAMESPACE} (run `sddc splatfarm up` first).")
    cmd = ["exec", "-n", SPLATFARM_NAMESPACE, pod, "--", "splatfarm", "enroll", "--pubkey", pubkey]
    if device_id:
        cmd += ["--device-id", device_id]
    if label:
        cmd += ["--label", label]
    if revoke:
        cmd += ["--revoke"]

    res = _kubectl(cmd, timeout=30)
    out = (res.stdout or res.stderr).strip()
    if res.returncode != 0:
        raise SddcError(f"enroll failed: {out[:300]}")
    click.echo(out)
