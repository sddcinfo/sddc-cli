"""Shared helpers for the ``sddc splatfarm`` command group.

splatfarm is the self-contained k3s-pod splat pipeline (capture → ingest →
extract → sfm → train → deliver) that runs on the GB10 (offline travel), on
amd-gaming (the zero-cost "first cloud endpoint"), and later on a single-box
cloud GPU VM. One Helm chart + an arch-matched image; the deploy *profile*
selects the values overlay and the GPU/LAN/cloudflared posture.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from sddc.commands.k3s._core import (
    _env_for_kubeconfig,
    _helm_install_chart,
    _splatfarm_helm_chart_path,
    _sudo_if_needed,
)
from sddc.output import SddcError

SPLATFARM_NAMESPACE = "splatfarm"
SPLATFARM_RELEASE = "splatfarm"
# Secret holding the viewer listener's tokens (chart default viewer.tokenSecretName).
# The in-pod viewer is FAIL-CLOSED: no secret → no listener. We create it (stable,
# reused across upgrades) at deploy time so the viewer comes up turnkey, instead of
# templating tokens through git/helm (which would churn the token on every upgrade).
SPLATFARM_VIEWER_SECRET = "splatfarm-viewer"  # noqa: S105 - k8s Secret resource name, not a credential

# profile -> values overlay (relative to the chart dir). `local` = the safe CPU
# base (fake stages, no GPU) so the control plane is deployable on any node;
# `cloud` = amd-gaming / single-box cloud GPU (GPU + cloudflared); `gb10` =
# offline aarch64 (GPU + LAN-direct, cloudflared OFF).
PROFILE_VALUES: dict[str, str | None] = {
    "local": None,  # base values.yaml
    "home": "values-home.yaml",  # amd-gaming on the home LAN: GPU + LAN-direct, no cloudflared
    "cloud": "values-cloud.yaml",
    "gb10": "values-gb10.yaml",
}


def _chart_dir() -> Path:
    chart = _splatfarm_helm_chart_path()
    if not (chart / "Chart.yaml").exists():
        raise SddcError(
            f"splatfarm Helm chart not found: {chart}. Clone the splatfarm repo "
            "to /data/repos/splatfarm, ~/splatfarm, or ~/sddcinfo/repos/splatfarm first."
        )
    return chart


def _values_file(profile: str) -> Path | None:
    """Resolve the values overlay for a profile, or None for the base values."""
    if profile not in PROFILE_VALUES:
        raise SddcError(f"unknown profile {profile!r}; expected one of {sorted(PROFILE_VALUES)}")
    overlay = PROFILE_VALUES[profile]
    if overlay is None:
        return None
    path = _chart_dir() / overlay
    if not path.exists():
        raise SddcError(f"values overlay missing for profile {profile!r}: {path}")
    return path


def _kubectl(args: list[str], *, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess:
    """Run a kubectl command with the operator kubeconfig + sudo-if-needed."""
    return subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


def _pod_name() -> str | None:
    """Name of the running splatfarm pod, or None if not up yet."""
    res = _kubectl(
        [
            "get",
            "pod",
            "-n",
            SPLATFARM_NAMESPACE,
            "-l",
            f"app.kubernetes.io/name={SPLATFARM_RELEASE}",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ]
    )
    name = res.stdout.strip()
    return name or None


def viewer_tokens() -> tuple[str, str] | None:
    """The live viewer (token, admin_token) from the in-cluster Secret, or None if
    the secret is absent (viewer fail-closed / not yet deployed). Used by
    `sddc splatfarm viewer-url` to print the tokenized link."""
    import base64

    res = _kubectl(
        [
            "get",
            "secret",
            SPLATFARM_VIEWER_SECRET,
            "-n",
            SPLATFARM_NAMESPACE,
            "-o",
            "jsonpath={.data.VIEWER_TOKEN}{'|'}{.data.ADMIN_TOKEN}",
        ]
    )
    if res.returncode != 0 or "|" not in res.stdout:
        return None
    vt_b64, _, at_b64 = res.stdout.strip().partition("|")
    if not vt_b64:
        return None
    vt = base64.b64decode(vt_b64).decode()
    at = base64.b64decode(at_b64).decode() if at_b64 else vt
    return vt, at


def _ensure_viewer_secret() -> None:
    """Create the viewer-token Secret if absent (stable across upgrades; reused if
    present). Mints a strong VIEWER_TOKEN + a SEPARATE stronger ADMIN_TOKEN so the
    listener (fail-closed without it) binds. Idempotent - never rotates an existing
    token (that would break saved bookmarks / paired devices)."""
    import secrets

    import click

    # Namespace must exist before the secret (helm --create-namespace runs later).
    _kubectl(["create", "namespace", SPLATFARM_NAMESPACE], check=False)
    exists = _kubectl(
        [
            "get",
            "secret",
            SPLATFARM_VIEWER_SECRET,
            "-n",
            SPLATFARM_NAMESPACE,
            "-o",
            "name",
        ]
    )
    if exists.returncode == 0 and exists.stdout.strip():
        click.echo(f"Viewer secret: reusing existing {SPLATFARM_VIEWER_SECRET} (token unchanged)")
        return
    res = _kubectl(
        [
            "create",
            "secret",
            "generic",
            SPLATFARM_VIEWER_SECRET,
            "-n",
            SPLATFARM_NAMESPACE,
            f"--from-literal=VIEWER_TOKEN={secrets.token_urlsafe(24)}",
            f"--from-literal=ADMIN_TOKEN={secrets.token_urlsafe(32)}",
        ]
    )
    if res.returncode != 0:
        raise SddcError(f"could not create viewer secret: {(res.stderr or res.stdout)[:300]}")
    click.echo(f"Viewer secret: created {SPLATFARM_VIEWER_SECRET} (VIEWER_TOKEN + ADMIN_TOKEN)")


def deploy_splatfarm(profile: str, wait_timeout: int, extra_args: list[str] | None = None) -> None:
    """Helm upgrade --install the splatfarm chart with the profile's overlay.

    Shared by `sddc splatfarm up` and `sddc k3s deploy --stack splatfarm` so both
    surfaces deploy identically."""
    import click

    chart = _chart_dir()
    vals = _values_file(profile)
    click.secho(f"\n=== Deploying splatfarm ({profile} profile) ===", bold=True)
    click.echo(f"Chart: {chart}")
    click.echo(f"Namespace: {SPLATFARM_NAMESPACE}")
    click.echo(f"Values: {vals if vals else '(base values.yaml - CPU/fake-stages)'}")

    # Ensure the fail-closed viewer listener has its token Secret before install.
    _ensure_viewer_secret()

    ok, detail = _helm_install_chart(
        release=SPLATFARM_RELEASE,
        chart_path=str(chart),
        namespace=SPLATFARM_NAMESPACE,
        values_file=str(vals) if vals else None,
        wait_timeout=wait_timeout,
        extra_args=extra_args,
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (splatfarm): {detail[:500]}")
    click.echo(f"Helm deploy OK: {detail[:200]}")
