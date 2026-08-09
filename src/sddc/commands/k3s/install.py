"""sddc k3s install - install k3s + NVIDIA Container Toolkit."""

from __future__ import annotations

import click

from sddc.commands.k3s._core import (
    _env_for_kubeconfig,
    _install_k3s,
    _install_nvidia_container_toolkit,
    _k3s_service_active,
    _setup_operator_kubeconfig,
    _sudo_if_needed,
    ensure_nvidia_cdi_specs,
    mask_legacy_container_runtimes,
    reconcile_k3s_config,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
@click.option("--force", is_flag=True, help="Re-install even if already present.")
@click.option(
    "--profile",
    type=click.Choice(["gb10", "amd", "cloud"], case_sensitive=False),
    default="gb10",
    show_default=True,
    help="Target profile. The install itself is arch-agnostic (k3s + NVIDIA "
    "toolkit are identical on x86_64); the flag documents intent, pairs with "
    "`sddc k3s preflight --profile`, and gates config reconcile. gb10 rewrites "
    "the k3s config on drift; amd (amd-gaming) and cloud are assert-only "
    "(never rewrite the box's own k3s config). cloud is a legacy alias for amd.",
)
def install(force: bool, profile: str) -> None:
    """Install k3s + NVIDIA Container Toolkit.

    \b
    Idempotent. Steps:
      1. Install k3s binary + service
      2. Install NVIDIA Container Toolkit for containerd
      2b. Mask standalone docker/containerd (k3s is the only runtime)
      3. Verify k3s node is Ready

    GPU access uses the passthrough model (runtimeClassName: nvidia +
    NVIDIA_VISIBLE_DEVICES=all), so no k8s device plugin is installed -
    the single GPU is shared by all pods without scheduler accounting. The
    `cloud` profile (amd-gaming / single-box cloud GPU VM) installs identically
    to `gb10` - k3s + the NVIDIA toolkit are arch-agnostic. Re-running skips each
    step if already done; --force re-does.
    """
    click.echo(f"=== k3s install ({profile} profile) ===")
    # --- Step 1: k3s binary + service ----------------------------------
    if not force and _k3s_service_active():
        click.echo("[1/2] k3s service already active - reconciling config ...")
        # Convergent on gb10: an already-running k3s must still pick up config
        # changes (e.g. newly-disabled addons). Skipping entirely is how
        # traefik/servicelb survived on boxes installed by an older CLI. On amd /
        # cloud this is assert-only: reconcile reads the live config and reports,
        # but never rewrites (that would take the box's own cluster down).
        if profile == "gb10":
            if reconcile_k3s_config(profile):
                click.echo("  config.yaml changed - k3s restarted to apply (disabled addons removed).")
            else:
                click.echo("  config.yaml already current.")
        else:
            reconcile_k3s_config(profile)
    else:
        click.echo("[1/2] Installing k3s ...")
        ok, detail = _install_k3s()
        if not ok:
            raise SddcError(f"k3s install failed: {detail}")
        click.echo(f"  {detail}")

    # --- Operator kubeconfig: kubectl/helm without sudo ----------------
    # Always ensure (idempotent) so the already-active branch above - which
    # skips _install_k3s - still installs/refreshes ~<operator>/.kube/config.
    ok, detail = _setup_operator_kubeconfig()
    if ok:
        click.echo(f"  {detail}")
    else:
        click.echo(f"  WARNING: operator kubeconfig not set up: {detail}")

    # --- Step 2: NVIDIA Container Toolkit ------------------------------
    if not force:
        try:
            import shutil as _sh

            if _sh.which("nvidia-ctk"):
                click.echo("[2/2] NVIDIA Container Toolkit already installed - skipping.")
            else:
                raise RuntimeError("not installed")
        except RuntimeError:
            ok, detail = _install_nvidia_container_toolkit()
            if not ok:
                raise SddcError(f"NVIDIA Container Toolkit install failed: {detail}")
            click.echo(f"  {detail}")
    else:
        ok, detail = _install_nvidia_container_toolkit()
        if not ok:
            raise SddcError(f"NVIDIA Container Toolkit install failed: {detail}")
        click.echo(f"  {detail}")

    # GPU CDI specs: ALWAYS (re)generate, even on the "already installed" skip
    # path above. A toolkit installed before this logic existed leaves /etc/cdi
    # without the management.nvidia.com/gpu spec the nvidia runtime injects into
    # every GPU pod, and each one then CrashLoops on an unresolvable-CDI
    # StartError. Non-fatal: a generation hiccup must not block the rest of the
    # bring-up, but it is loud so the operator sees it.
    ok, detail = ensure_nvidia_cdi_specs()
    click.echo(f"  {detail}" if ok else f"  WARNING: GPU CDI specs not generated: {detail}")

    # --- k3s-only invariant: mask the compose-era docker/containerd ----
    # k3s is the ONLY container runtime. The standalone docker + containerd
    # daemons (if present from an older image) are masked so they can never
    # start on boot or resurrect the eradicated localhost backend path.
    if mask_legacy_container_runtimes():
        click.echo("  masked standalone docker/containerd (k3s embedded containerd is authoritative).")

    # --- Step 3: Verify ------------------------------------------------
    click.echo("\nVerifying k3s node status ...")
    try:
        import subprocess

        result = subprocess.run(
            _sudo_if_needed(["kubectl", "get", "nodes", "-o", "wide"]),
            capture_output=True,
            text=True,
            timeout=30,
            env=_env_for_kubeconfig(),
        )
        if result.returncode == 0:
            click.echo(result.stdout)
        else:
            click.echo(f"  WARNING: kubectl get nodes failed: {result.stderr[:200]}")
            click.echo("  This may be expected if k3s is still booting. Retry in 30s.")
    except FileNotFoundError:
        click.echo("  WARNING: kubectl not found - cannot verify node status.")
    except subprocess.TimeoutExpired:
        click.echo("  WARNING: kubectl get nodes timed out.")

    click.echo("\nk3s install complete.")
