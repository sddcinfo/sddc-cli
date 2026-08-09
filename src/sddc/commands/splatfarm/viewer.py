"""sddc splatfarm viewer-url / viewer-ca: reach + trust the in-pod browser/VR viewer.

The viewer is a SEPARATE, token-gated HTTPS listener bound to the node's LAN/AP
hostPort (NOT the coordinator WS, NOT the ClusterIP-only job API). It serves the UI
+ trained splats read-only, plus an admin surface under a stronger token.

* ``viewer-url`` prints the tokenized link a browser opens (the token comes from the
  in-cluster ``splatfarm-viewer`` Secret the deploy created; ``--admin`` prints the
  admin-scoped link instead).
* ``viewer-ca`` exports the pod's local-CA certificate (the trust anchor); install
  it once on a Mac/iPhone/Quest so HTTPS loads with no warning, which WebGPU and
  WebXR both require (a plain self-signed cert is unreliable for Quest WebXR).
"""

from __future__ import annotations

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    SPLATFARM_RELEASE,
    SPLATFARM_VIEWER_SECRET,
    _kubectl,
    _pod_name,
    viewer_tokens,
)
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError


@splatfarm.command(name="viewer-url")
@click.option(
    "--host",
    "hosts",
    multiple=True,
    required=True,
    help="Node LAN/AP address the browser dials (repeatable; e.g. 192.168.3.60 at "
    "home, 10.42.0.1 for the GB10 AP). The NODE address, not the pod IP.",
)
@click.option(
    "--port",
    default=443,
    show_default=True,
    type=int,
    help="Viewer hostPort (viewer.hostPort in the deploy values; 443 on every box).",
)
@click.option("--no-tls", is_flag=True, help="Build an http:// link (viewer.tls=false; no WebGPU/VR).")
@click.option("--admin", is_flag=True, help="Print the admin-scoped link (data-management panel).")
def viewer_url(hosts: tuple[str, ...], port: int, no_tls: bool, admin: bool) -> None:
    """Print the tokenized viewer link(s) for the running pod.

    The token is read from the in-cluster ``splatfarm-viewer`` Secret (the deploy
    creates it; the listener is fail-closed without it). HTTPS by default because
    WebGPU + WebXR need a secure context, so trust the CA once with
    ``sddc splatfarm viewer-ca``."""
    toks = viewer_tokens()
    if toks is None:
        raise SddcError(
            f"no viewer token found (secret {SPLATFARM_VIEWER_SECRET} in namespace "
            f"{SPLATFARM_NAMESPACE}). Deploy splatfarm first (`sddc splatfarm up`); the "
            "viewer listener is fail-closed without it."
        )
    viewer_token, admin_token = toks
    token = admin_token if admin else viewer_token
    scheme = "http" if no_tls else "https"
    scope = "admin" if admin else "viewer"
    click.secho(f"splatfarm {scope} viewer ({scheme.upper()}):", bold=True)
    for h in hosts:
        click.echo(f"  {scheme}://{h}:{port}/?t={token}")
    if not no_tls:
        click.echo("\nIf the browser/Quest warns on the cert, install the CA once:")
        click.echo("  sddc splatfarm viewer-ca")


@splatfarm.command(name="viewer-ca")
@click.option(
    "--out",
    "out_path",
    default=None,
    type=click.Path(),
    help="Write the CA PEM to this file (default: print to stdout).",
)
@click.option(
    "--fingerprint",
    is_flag=True,
    help="Print the CA SHA-256 fingerprint only (trust-stability check across redeploys).",
)
@click.option(
    "--rotate", is_flag=True, help="DESTRUCTIVE: re-mint the CA + restart the pod. Invalidates every device's trust."
)
def viewer_ca(out_path: str | None, fingerprint: bool, rotate: bool) -> None:
    """Export / fingerprint / rotate the viewer's local-CA certificate (the trust anchor).

    Execs the running pod's own ``splatfarm viewer-ca`` so the value is read from the
    SAME persisted CA the live leaf is issued from. Default: export the PEM, install it
    once per device (Keychain → "Always Trust" on macOS/iOS; Settings → Security →
    Install on Quest) so the HTTPS viewer loads with no warning (WebGPU + WebXR need it).

    --fingerprint prints just the anchor id (compare before/after a redeploy to confirm
    trust was preserved). --rotate deliberately re-mints the CA and restarts the pod so
    the new leaf is served, then re-run this command (no flag) on every device."""
    if fingerprint and rotate:
        raise SddcError("--fingerprint and --rotate are mutually exclusive.")
    pod = _pod_name()
    if not pod:
        raise SddcError(f"no running splatfarm pod in namespace {SPLATFARM_NAMESPACE} (run `sddc splatfarm up` first).")
    flag = ["--fingerprint"] if fingerprint else ["--rotate"] if rotate else []
    res = _kubectl(
        ["exec", "-n", SPLATFARM_NAMESPACE, pod, "--", "splatfarm", "viewer-ca", *flag],
        timeout=30,
    )
    out = (res.stdout or res.stderr).strip()
    if res.returncode != 0:
        raise SddcError(f"viewer-ca failed: {out[:300]}")

    if fingerprint:
        click.echo(out)
        return
    if rotate:
        click.echo(out)  # the pod prints the new fingerprint + re-trust note on stderr
        # Restart so `serve` re-issues the leaf under the new CA and serves it. Select by
        # label (the deployment name is `splatfarm.fullname`, release-dependent, not a
        # hardcoded "splatfarm"), matching how _pod_name() resolves the pod.
        rr = _kubectl(
            [
                "rollout",
                "restart",
                "deployment",
                "-n",
                SPLATFARM_NAMESPACE,
                "-l",
                f"app.kubernetes.io/name={SPLATFARM_RELEASE}",
            ],
            timeout=30,
        )
        if rr.returncode != 0:
            raise SddcError(f"CA rotated but pod restart failed: {(rr.stderr or rr.stdout)[:200]}")
        click.echo("Pod restarting with the new CA. Re-trust every device: `sddc splatfarm viewer-ca`.")
        return

    if "BEGIN CERTIFICATE" not in out:
        raise SddcError(f"viewer-ca export failed: {out[:300]}")
    if out_path:
        with open(out_path, "w") as f:
            f.write(out + "\n")
        click.echo(f"CA written to {out_path}")
        click.echo("Install it (one-time):")
        click.echo(
            f"  macOS:  sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain {out_path}"
        )
        click.echo("  iOS/Quest: AirDrop/transfer the file → Settings → install + trust the profile.")
    else:
        click.echo(out)
