"""sddc gb10 onboard - zero-touch fresh GB10 setup via k3s.

Orchestrates the full 12-step onboard flow for a machine that has Ubuntu
pre-installed (either via PXE/autoinstall or manual). All backends run in
k3s - Docker is never used.

Usage:
  sddc gb10 onboard [--provisioning-server=http://10.88.0.1] [--enable-diarization]
                    [--mode=customer|demo|ci] [--manifest=<path>]

In customer mode (default): interactive tty prompts.
In ci mode: non-interactive; reads HF_TOKEN from env; requires --manifest.

When --provisioning-server is set (the canonical first-boot path), every
artifact - repos, wheels, the target python version, the wheel filenames - is
resolved from the provisioning server's manifest.yaml, the single source of
truth (no per-artifact sidecars). Progress is reported to the server via
heartbeats so the admin shell can show per-stage status.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from enum import StrEnum
from pathlib import Path

import click

from sddc.commands.gb10 import gb10
from sddc.commands.gb10_git import checkout_latest_tag, public_repo_url, set_origin_to_public
from sddc.output import SddcError


class OnboardStage(StrEnum):
    """Heartbeat stage contract - MUST match the provision-api's enum.

    The provision-api validates every /heartbeat against this exact set and
    rejects unknown values with HTTP 400, so a typo on either side fails loud.
    """

    TARGET_PYTHON_RESOLVED = "target_python_resolved"
    SYSTEM_DEPS = "system_deps"
    K3S_INSTALL = "k3s_install"
    CLONE_MEETING_SCRIBE = "clone_meeting_scribe"
    CLONE_AUTOSRE = "clone_autosre"
    CONFIGURE_SYSTEM = "configure_system"
    AP_SURVIVABILITY = "ap_survivability"
    VENV_SETUP = "venv_setup"
    IMPORT_IMAGES = "import_images"
    HELM_DEPLOY = "helm_deploy"
    AUTOSRE_K3S_ENABLE = "autosre_k3s_enable"
    MEETING_SCRIBE_K3S_ENABLE = "meeting_scribe_k3s_enable"
    VALIDATE = "validate"
    COMPLETE = "complete"


# ─────────────────────────────────────────────────────────────────────────────
# Heartbeat producer (A10)
# ─────────────────────────────────────────────────────────────────────────────


def _read_primary_mac() -> str:
    """Return the MAC of the interface carrying the default route (best effort)."""
    try:
        route = subprocess.run(
            ["ip", "route", "show", "default"], capture_output=True, text=True, timeout=5, check=False
        )
        iface = ""
        toks = route.stdout.split()
        for i, t in enumerate(toks):
            if t == "dev" and i + 1 < len(toks):
                iface = toks[i + 1]
                break
        if iface:
            addr = Path(f"/sys/class/net/{iface}/address")
            if addr.exists():
                return addr.read_text().strip()
    except Exception:
        pass
    return "unknown"


def _emit_heartbeat(stage: OnboardStage, *, phase: str = "ok", detail: str = "") -> None:
    """POST stage progress to ${SDDC_PROVISIONING_SERVER}/heartbeat (no-op if unset).

    Pure-stdlib urllib - at step 1 the customer venv doesn't exist yet, so we
    can't rely on httpx/requests. Errors are swallowed: onboarding must succeed
    even if the provisioning server was torn down mid-flow.
    """
    server = os.environ.get("SDDC_PROVISIONING_SERVER", "").rstrip("/")
    if not server:
        return
    import urllib.request

    body = json.dumps({"mac": _read_primary_mac(), "stage": stage.value, "phase": phase, "detail": detail}).encode()
    req = urllib.request.Request(  # noqa: S310 (LAN-local trusted endpoint)
        f"{server}/heartbeat", data=body, headers={"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(req, timeout=5).read()  # noqa: S310
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Manifest consumer (A9d) - single source of truth for target python + wheels
# ─────────────────────────────────────────────────────────────────────────────


def _fetch_manifest(provisioning_server: str | None) -> dict:
    """Fetch + parse the provisioning manifest.yaml (A4b schema)."""
    import yaml

    if not provisioning_server:
        local = Path("/data/provision/manifest.yaml")
        if local.exists():
            return yaml.safe_load(local.read_text()) or {}
        raise SddcError(
            "no --provisioning-server set and no /data/provision/manifest.yaml - "
            "cannot resolve target_python or wheel filenames"
        )
    import urllib.request

    url = f"{provisioning_server.rstrip('/')}/manifest.yaml"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310
            return yaml.safe_load(r.read()) or {}
    except Exception as exc:
        raise SddcError(f"failed to fetch manifest from {url}: {exc}") from exc


def _fetch_target_python(manifest: dict) -> str:
    tp = manifest.get("target_python")
    if not tp:
        raise SddcError("provisioning manifest missing target_python - regenerate via `sddc gb10 serve up`")
    return str(tp)


def _resolve_python(target_py: str) -> str:
    """Resolve the python<target_py> interpreter used to build the target venvs.

    The offline wheelhouse is built with the provisioning host's python, so its
    C-extension wheels (cffi, etc.) carry that minor version's ABI tag (cp3NN).
    The target venv MUST use the SAME minor version or those wheels resolve to
    "no matching distribution". We therefore refuse to fall back to the system
    ``python3`` (DGX OS ships 3.12) - that silently builds an ABI-mismatched
    venv. mise installs the interpreter off-PATH for the onboard user, so search
    the deterministic install locations directly. Any patch of the minor version
    is fine (the ABI tag is the minor, not the patch).
    """
    name = f"python{target_py}"
    for cand in (
        shutil.which(name),
        f"/usr/local/bin/{name}",
        f"/opt/mise/installs/python/{target_py}/bin/{name}",
        str(Path.home() / ".local" / "share" / "mise" / "installs" / "python" / target_py / "bin" / name),
    ):
        if cand and Path(cand).exists():
            return cand
    raise SddcError(
        f"required interpreter {name} not found (searched PATH, /usr/local/bin, and the mise "
        f"install paths). The offline wheelhouse is built for {name}'s ABI; refusing to fall "
        f"back to the system python3 - it would mismatch every C-extension wheel."
    )


# Backend URL keys the retired .env-mirroring flow used to manage. The app now
# dials the static ClusterIP pins (k3s/registry.py) as constants, and a seeded
# .env carrying one of these would silently outrank them - so the seed strips
# any such line from .env.example. `sddc k3s validate` (pristine-config phase)
# fails if they ever reappear.
_DEPRECATED_BACKEND_URL_KEYS = (
    "SCRIBE_ASR_VLLM_URL",
    "SCRIBE_TTS_VLLM_URL",
    "SCRIBE_DIARIZE_URL",
    "SCRIBE_TRANSLATE_VLLM_URL",
)


def _ensure_env_file(ms_root: Path, enable_diarization: bool) -> None:
    """Seed the app's ``.env`` from ``.env.example`` on a fresh clone.

    The host server reads its non-URL ``SCRIBE_*`` config (profile, translate
    backend, language pair, queue knobs, …) from ``<repo>/.env``. A fresh clone
    only carries the committed ``.env.example``; ``bootstrap --prepare-only``
    never creates ``.env``. Backend addresses are NOT part of the seed: the app
    dials the pinned ClusterIP constants, so any backend URL key in the example
    file is stripped.

    ``.env.example`` ships ``SCRIBE_DIARIZE=true``, but the onboard only deploys
    the pyannote pod under ``--enable-diarization`` - so when it's off, flip the
    seed to ``false`` to avoid preflighting an absent diarize backend.
    """
    env_file = ms_root / ".env"
    if env_file.exists():
        return
    example = ms_root / ".env.example"
    if not example.exists():
        click.echo(f"  WARNING: no .env or .env.example in {ms_root} - app config may be incomplete")
        return
    seeded = [
        line
        for line in example.read_text().splitlines()
        if line.split("=", 1)[0].strip() not in _DEPRECATED_BACKEND_URL_KEYS
    ]
    content = "\n".join(seeded) + "\n"
    if not enable_diarization:
        content = content.replace("SCRIBE_DIARIZE=true", "SCRIBE_DIARIZE=false")
    env_file.write_text(content)
    click.echo(f"  seeded {env_file} from .env.example (diarize={'on' if enable_diarization else 'off'})")


def _ensure_state_dir() -> None:
    """Pre-create the meeting-scribe state dir owned by the operator.

    The app's ``/var/lib/meeting-scribe`` is created lazily by ``setup_state``
    (``mkdir(parents=True)``), but the server runs UNPRIVILEGED and cannot make
    a directory under root-owned ``/var/lib``. Nothing else in the flow creates
    it (the main unit has no ``StateDirectory=``), so the headless ``appliance
    claim`` fails on a fresh box. Create it here via sudo, owned by the operator
    this onboard runs as, so the claim's ``setup.lock`` opens cleanly.
    """
    import getpass

    operator = getpass.getuser()
    state_dir = "/var/lib/meeting-scribe"
    r = subprocess.run(
        ["sudo", "install", "-d", "-m", "0700", "-o", operator, "-g", operator, state_dir],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError(f"failed to create {state_dir} (owner={operator}): {r.stderr.strip()[:200]}")
    click.echo(f"  state dir {state_dir} ready (owner={operator})")


# ─────────────────────────────────────────────────────────────────────────────
# CLI command
# ─────────────────────────────────────────────────────────────────────────────


@gb10.command()
@click.option(
    "--provisioning-server",
    envvar="SDDC_PROVISIONING_SERVER",
    default=None,
    help="Base HTTP URL of provisioning server (e.g. http://10.88.0.1). "
    "When set, all artifacts (manifest, repos, wheels) are fetched from there "
    "- no outbound internet required.",
)
@click.option(
    "--manifest",
    "manifest_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Path to a local manifest.yaml (overrides provisioning-server lookup).",
)
@click.option(
    "--enable-diarization",
    is_flag=True,
    default=False,
    help="Enable pyannote speaker diarization (requires HuggingFace EULA + HF_TOKEN).",
)
@click.option(
    "--mode",
    type=click.Choice(["customer", "demo", "ci"], case_sensitive=False),
    default="customer",
    show_default=True,
    help="Onboard mode: customer (interactive tty), demo, or ci (non-interactive).",
)
def onboard(
    provisioning_server: str | None,
    manifest_path: Path | None,
    enable_diarization: bool,
    mode: str,
) -> None:
    """Zero-touch fresh GB10 onboard - k3s-native, no Docker.

    \b
    Steps:
      1. System dependency check (nvidia-smi, disk, target python)
      2. Install k3s + NVIDIA device plugin
      3. Clone/update meeting-scribe repo (from provisioning bundle or GitHub)
      4. Clone/update autosre repo
      5. Configure system (TLS, WiFi, sudoers, systemd units)
      6. Python venvs (offline wheelhouse install of both packages)
      7. WiFi AP - `meeting-scribe wifi up` creates+binds DellDemo-AP, then
         `sddc gb10 ap install-service` makes it boot-survivable
      8. Import container images into k3s containerd
      9. Deploy both Helm stacks (meeting-scribe + autosre)
     10. autosre k3s enable
     11. meeting-scribe server: install-service + `sddc k3s enable` (wire to
         k3s backends) + start on https://10.42.0.1:443
     12. Final validation

    HuggingFace is intentionally skipped at onboard (HF_HUB_OFFLINE forced on
    every meeting-scribe child); model credentials are entered post-install
    from the meeting-scribe UI.
    """
    if provisioning_server:
        provisioning_server = provisioning_server.rstrip("/")

    ci_mode = mode == "ci"
    if ci_mode and manifest_path is None and provisioning_server is None:
        raise SddcError("--mode=ci requires either --manifest or --provisioning-server")

    # `systemctl --user` (install-service, app start) needs the operator's user
    # bus. A real login session gets XDG_RUNTIME_DIR from pam_systemd, but a
    # headless/ci invocation (sudo -u, sddc-onboard.service) may not - derive it
    # from the operator uid when the lingered user manager's runtime dir exists.
    _runtime = Path(f"/run/user/{os.getuid()}")
    if "XDG_RUNTIME_DIR" not in os.environ and _runtime.is_dir():
        os.environ["XDG_RUNTIME_DIR"] = str(_runtime)
        os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={_runtime}/bus")

    if enable_diarization:
        hf_token = os.environ.get("HF_TOKEN", "")
        if not hf_token and not ci_mode:
            hf_token = click.prompt("HuggingFace token (HF_TOKEN, for pyannote EULA)", hide_input=True)
        if not hf_token:
            raise SddcError("--enable-diarization requires HF_TOKEN env var or interactive prompt")
        os.environ["HF_TOKEN"] = hf_token

    # ── Resolve manifest contract (target python + wheel filenames) ──────────
    import yaml

    if manifest_path is not None:
        manifest = yaml.safe_load(manifest_path.read_text()) or {}
    else:
        manifest = _fetch_manifest(provisioning_server)
    target_py = _fetch_target_python(manifest)
    _emit_heartbeat(OnboardStage.TARGET_PYTHON_RESOLVED, detail=f"python{target_py}")

    click.secho("\n=== sddc gb10 onboard ===", bold=True)
    click.echo(f"Mode:               {mode}")
    click.echo(f"Provisioning server:{provisioning_server or '(none - using internet)'}")
    click.echo(f"Target python:      {target_py}")
    click.echo(f"Diarization:        {'enabled' if enable_diarization else 'disabled'}")

    # ── Step 1: System dependency check ──────────────────────────────────────
    _step("1/12", "System dependency check")
    _emit_heartbeat(OnboardStage.SYSTEM_DEPS, phase="start")
    try:
        _check_system_deps(target_py)
    except SddcError as exc:
        _emit_heartbeat(OnboardStage.SYSTEM_DEPS, phase="fail", detail=str(exc))
        raise
    _emit_heartbeat(OnboardStage.SYSTEM_DEPS, phase="ok")

    # ── Step 2: Install k3s + NVIDIA device plugin ───────────────────────────
    _step("2/12", "Install k3s + NVIDIA device plugin")
    _emit_heartbeat(OnboardStage.K3S_INSTALL, phase="start")
    _sddc_run(["k3s", "install"])
    _emit_heartbeat(OnboardStage.K3S_INSTALL, phase="ok")

    # ── Step 3: Clone/update meeting-scribe repo ─────────────────────────────
    _step("3/12", "Clone meeting-scribe repo")
    _emit_heartbeat(OnboardStage.CLONE_MEETING_SCRIBE, phase="start")
    ms_root = _clone_or_update_repo(
        name="meetingscribe",
        local_path=Path.home() / "meetingscribe",
        provisioning_server=provisioning_server,
    )
    _emit_heartbeat(OnboardStage.CLONE_MEETING_SCRIBE, phase="ok")

    # ── Step 4: Clone/update autosre repo ───────────────────────────────────
    _step("4/12", "Clone autosre repo")
    _emit_heartbeat(OnboardStage.CLONE_AUTOSRE, phase="start")
    autosre_root = _clone_or_update_repo(
        name="autosre",
        local_path=Path.home() / "autosre",
        provisioning_server=provisioning_server,
    )
    _emit_heartbeat(OnboardStage.CLONE_AUTOSRE, phase="ok")

    # ── Step 5: System configuration ─────────────────────────────────────────
    _step("5/12", "System configuration (TLS, WiFi, sudoers, systemd units)")
    _emit_heartbeat(OnboardStage.CONFIGURE_SYSTEM, phase="start")
    # Install the EXACT staged python into mise's tree first, so bootstrap.sh's
    # `mise install` is a satisfied offline no-op (mise install hits GitHub).
    _ensure_mise_python(manifest, provisioning_server)
    _run_bootstrap_prepare_only(ms_root, target_py, manifest)
    _emit_heartbeat(OnboardStage.CONFIGURE_SYSTEM, phase="ok")

    # ── Step 6: Python venvs ─────────────────────────────────────────────────
    # MUST precede the AP: `meeting-scribe wifi up` (next step) lives in the
    # meeting-scribe venv and is what CREATES the DellDemo-AP NM profile that
    # the survivability unit wraps.
    _step("6/12", "Python venvs (offline wheel install)")
    _emit_heartbeat(OnboardStage.VENV_SETUP, phase="start")
    try:
        _setup_venvs(
            ms_root=ms_root,
            autosre_root=autosre_root,
            provisioning_server=provisioning_server,
            target_py=target_py,
        )
    except SddcError as exc:
        _emit_heartbeat(OnboardStage.VENV_SETUP, phase="fail", detail=str(exc))
        raise
    _emit_heartbeat(OnboardStage.VENV_SETUP, phase="ok")

    # ── Lifeline FIRST (before the heavy image/helm/model steps) ─────────────
    # Stand up the :4443 admin console + remote-support lifeline now, so the box
    # stays reachable even if a later heavy step (image import, helm --wait, the
    # multi-GB model pre-cache) hangs. Non-fatal: a lifeline hiccup must not abort
    # onboarding. Progress is reported as detail on an existing heartbeat stage
    # (no new OnboardStage - the enum is a strict cross-repo contract).
    _step("6b/12", "Operator lifeline (:4443 console + remote support)")
    try:
        _sddc_run(["gb10", "ensure-lifeline"], timeout=600)
        _emit_heartbeat(OnboardStage.CONFIGURE_SYSTEM, phase="ok", detail="lifeline up: :4443 console + remote support")
    except SddcError as exc:
        click.secho(f"  WARNING: lifeline setup incomplete (non-fatal): {exc}", fg="yellow")
        _emit_heartbeat(OnboardStage.CONFIGURE_SYSTEM, phase="ok", detail=f"lifeline degraded: {exc}")

    # ── WARP egress config (free tier, tunnel left DOWN) ─────────────────────
    # Provision a free-tier wgcf WARP profile so the :4443 WARP toggle has a
    # config to bring up. Idempotent: a no-op if WARP is already configured (it
    # never clobbers an existing WARP+ profile). Best-effort and tunnel-down:
    # WARP stays off by default, an operator turns it on from the console. A
    # network/wgcf hiccup here must not abort onboarding.
    _step("6c/12", "WARP egress config (free tier, tunnel left off)")
    try:
        _sddc_run(["gb10", "warp", "setup"], timeout=120)
        _emit_heartbeat(
            OnboardStage.CONFIGURE_SYSTEM, phase="ok", detail="WARP egress provisioned (free, off by default)"
        )
    except SddcError as exc:
        click.secho(f"  WARNING: WARP egress not provisioned (non-fatal): {exc}", fg="yellow")
        _emit_heartbeat(OnboardStage.CONFIGURE_SYSTEM, phase="ok", detail=f"WARP egress setup skipped: {exc}")

    # ── Step 7: WiFi AP + survivability service ──────────────────────────────
    # `meeting-scribe wifi up` (admin mode) CREATES + brings up the DellDemo-AP
    # NM profile and binds the hotspot at 10.42.0.1; `sddc gb10 ap
    # install-service` then wraps that now-existing profile in the
    # boot-survivable gb10-hotspot.service. bootstrap --prepare-only does NOT
    # create the AP profile despite its banner - this step is the only creator.
    _step("7/12", "WiFi AP (DellDemo-AP) + survivability service")
    _emit_heartbeat(OnboardStage.AP_SURVIVABILITY, phase="start")
    try:
        _ms_run(ms_root, ["wifi", "up"], timeout=300)
        _sddc_run(["gb10", "ap", "install-service"])
    except SddcError as exc:
        _emit_heartbeat(OnboardStage.AP_SURVIVABILITY, phase="fail", detail=str(exc))
        raise
    _emit_heartbeat(OnboardStage.AP_SURVIVABILITY, phase="ok")

    # ── Step 8: Import images ────────────────────────────────────────────────
    _step("8/12", "Import container images into k3s containerd")
    _emit_heartbeat(OnboardStage.IMPORT_IMAGES, phase="start")
    import_args = ["k3s", "import-images"]
    if provisioning_server:
        import_args += ["--provisioning-server", provisioning_server]
    # Import exactly the set serve staged (recorded in the manifest) - not the
    # k3s default list, which drifts from staging and includes images this
    # appliance doesn't ship (e.g. autoswe). Empty list → import-images default.
    for img in manifest.get("images", []):
        import_args += ["--images", img]
    _sddc_run(import_args)
    _emit_heartbeat(OnboardStage.IMPORT_IMAGES, phase="ok")

    # ── Step 9: Deploy Helm stacks ───────────────────────────────────────────
    # Deploy exactly the stacks this onboard provisioned: meeting-scribe +
    # autosre. NOT `--stack all` - that also pulls in autoswe, a separate product
    # the onboard never clones (steps 3-4), so `all` fails on the missing chart.
    _step("9/12", "Deploy meeting-scribe + autosre Helm stacks")
    _emit_heartbeat(OnboardStage.HELM_DEPLOY, phase="start")
    _ensure_helm(provisioning_server)  # k3s/DGX ship no helm; deploys run `sudo helm`
    for stack in ("meeting-scribe", "autosre"):
        deploy_args = ["k3s", "deploy", "--stack", stack, "--wait-timeout", "600"]
        if enable_diarization and stack == "meeting-scribe":
            deploy_args.append("--enable-diarization")
        _sddc_run(deploy_args)
    _emit_heartbeat(OnboardStage.HELM_DEPLOY, phase="ok")

    # ── Step 10: autosre k3s enable ───────────────────────────────────────────
    # Backend URLs are the static ClusterIP pins (k3s/registry.py); the enable
    # is a health gate + unit regen + restart, nothing is written to .env.
    _step("10/12", "autosre k3s enable (health-gate pinned vLLM + restart host clients)")
    _emit_heartbeat(OnboardStage.AUTOSRE_K3S_ENABLE, phase="start")
    # Seed .env from .env.example BEFORE the enable steps so the app's non-URL
    # config (profile, model ids, queue knobs) is present when it first starts.
    _ensure_env_file(ms_root, enable_diarization)
    _run_autosre_k3s_enable()
    _emit_heartbeat(OnboardStage.AUTOSRE_K3S_ENABLE, phase="ok")

    # ── Step 11: meeting-scribe server (install-service + k3s gate + start) ──
    # install-service writes the host systemd --user unit (--no-start); `sddc
    # k3s enable` health-gates the pinned in-cluster backends; then `start`
    # brings the server up on https://10.42.0.1:443 (needs the AP from step 7
    # already bound).
    _step("11/12", "meeting-scribe server (claim + install-service + k3s gate + start)")
    _emit_heartbeat(OnboardStage.MEETING_SCRIBE_K3S_ENABLE, phase="start")
    try:
        # The app runs unprivileged and cannot create its state dir under
        # root-owned /var/lib; pre-create it owned by the operator first.
        # (.env was already seeded before step 10.)
        _ensure_state_dir()
        # Headlessly claim the box (deterministic admin/guest creds +
        # setup-complete marker) so web/SSH sign-in works immediately -
        # there is no browser first-touch wizard. Idempotent; the net
        # daemon also runs this at startup.
        _ms_run(ms_root, ["appliance", "claim"], timeout=60)
        _ms_run(ms_root, ["install-service", "--no-start"], timeout=180)
        _sddc_run(["k3s", "enable"])
        _ms_run(ms_root, ["start"], timeout=300)
    except SddcError as exc:
        _emit_heartbeat(OnboardStage.MEETING_SCRIBE_K3S_ENABLE, phase="fail", detail=str(exc))
        raise
    _emit_heartbeat(OnboardStage.MEETING_SCRIBE_K3S_ENABLE, phase="ok")

    # ── Step 12: Final validation ─────────────────────────────────────────────
    _step("12/12", "Final validation (meeting-scribe validate --customer-flow)")
    _emit_heartbeat(OnboardStage.VALIDATE, phase="start")
    try:
        _run_final_validation()
    except SddcError as exc:
        _emit_heartbeat(OnboardStage.VALIDATE, phase="fail", detail=str(exc))
        raise
    _emit_heartbeat(OnboardStage.VALIDATE, phase="ok")

    _emit_heartbeat(OnboardStage.COMPLETE, detail="meeting-scribe live")
    click.secho("\n✓ onboard complete!", fg="green", bold=True)
    click.echo("  meeting-scribe: https://10.42.0.1")
    click.echo("  Run `sddc k3s status` to confirm all pods are Running.")


# ─────────────────────────────────────────────────────────────────────────────
# Step helpers
# ─────────────────────────────────────────────────────────────────────────────


def _step(label: str, description: str) -> None:
    click.secho(f"\n[{label}] {description}", bold=True)


def _sddc_run(args: list[str], timeout: int = 1800) -> None:
    """Run an `sddc` subcommand, streaming output; raise on failure."""
    sddc = shutil.which("sddc") or "sddc"
    click.echo(f"  $ sddc {' '.join(args)}")
    result = subprocess.run([sddc] + args, timeout=timeout)
    if result.returncode != 0:
        raise SddcError(f"`sddc {' '.join(args)}` failed (exit {result.returncode})")


def _ensure_helm(provisioning_server: str | None) -> None:
    """Install helm to /usr/local/bin if missing - the k3s deploys need it.

    Neither k3s nor the DGX OS image ships helm, so the deploy step otherwise
    fails with `sudo: helm: command not found`. Fetch the statically-linked
    binary the provisioning server staged at /bin/helm (offline-friendly) and
    install it for root (deploys run `sudo helm`).
    """
    if shutil.which("helm"):
        return
    if not provisioning_server:
        raise SddcError("helm is not installed and no --provisioning-server is set to fetch it from")
    import urllib.request

    url = f"{provisioning_server}/bin/helm"
    tmp = Path("/tmp/helm.bin")
    click.echo(f"  Installing helm from {url} ...")
    try:
        urllib.request.urlretrieve(url, tmp)  # noqa: S310
    except Exception as exc:
        raise SddcError(f"failed to fetch helm from {url}: {exc}") from exc
    result = subprocess.run(["sudo", "install", "-m", "0755", str(tmp), "/usr/local/bin/helm"], timeout=60, check=False)
    tmp.unlink(missing_ok=True)
    if result.returncode != 0:
        raise SddcError("failed to install helm to /usr/local/bin")
    click.secho("  helm installed to /usr/local/bin/helm.", fg="green")


def _ms_cli(ms_root: Path) -> str:
    """Resolve the meeting-scribe entrypoint built in the venv step.

    PATH first (matches a globally-linked install), then the repo venv the
    onboard just created. The venv is not activated process-wide, so the
    fallback is the common case on a fresh box.
    """
    cli = shutil.which("meeting-scribe")
    if not cli:
        venv_cli = ms_root / ".venv" / "bin" / "meeting-scribe"
        if venv_cli.exists():
            cli = str(venv_cli)
    if not cli:
        raise SddcError(f"meeting-scribe CLI not found (looked in {ms_root}/.venv/bin) - venv step failed")
    return cli


def _ms_run(ms_root: Path, args: list[str], *, timeout: int = 300) -> None:
    """Run a `meeting-scribe` subcommand from the repo venv; raise on failure.

    Forces the offline HF posture (HF_HUB_OFFLINE/TRANSFORMERS_OFFLINE) on the
    child env: model downloads never happen at onboard time - the operator
    enters HF credentials post-install via the meeting-scribe UI. meeting-scribe
    escalates its own nmcli/systemd ops via the bootstrap-granted NOPASSWD
    sudoers, so this runs as the onboard user (no outer sudo).
    """
    cli = _ms_cli(ms_root)
    env = dict(os.environ)
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    click.echo(f"  $ meeting-scribe {' '.join(args)}")
    result = subprocess.run([cli, *args], timeout=timeout, check=False, env=env)
    if result.returncode != 0:
        raise SddcError(f"`meeting-scribe {' '.join(args)}` failed (exit {result.returncode})")


def _check_system_deps(target_py: str) -> None:
    """Verify nvidia-smi, sufficient disk, and the target python interpreter."""
    errors: list[str] = []

    if not shutil.which("nvidia-smi"):
        errors.append("nvidia-smi not found - NVIDIA GPU driver required")
    else:
        result = subprocess.run(
            ["nvidia-smi", "-q", "--display=MEMORY"], capture_output=True, text=True, timeout=10, check=False
        )
        if result.returncode != 0:
            errors.append(f"nvidia-smi failed: {result.stderr[:100]}")

    try:
        stat = os.statvfs("/")
        free_gb = stat.f_bavail * stat.f_frsize / (1024**3)
        if free_gb < 200:
            errors.append(f"Insufficient disk: {free_gb:.0f} GB free, 200 GB required on /")
    except Exception as e:
        errors.append(f"Disk check failed: {e}")

    try:
        _resolve_python(target_py)
    except SddcError as exc:
        errors.append(str(exc))

    if errors:
        for e in errors:
            click.secho(f"  ERROR: {e}", fg="red")
        raise SddcError("System dependency check failed.")
    click.secho(f"  System dependencies OK (python{target_py}).", fg="green")


def _clone_or_update_repo(
    name: str,
    local_path: Path,
    provisioning_server: str | None,
) -> Path:
    """Clone the repo and wire it to track the PUBLIC release repo.

    Two seed paths, both ending on the latest public release tag with ``origin``
    pointed at the public GitHub repo (so a later ``sddc gb10 upgrade`` can fetch
    over the network):

    - **Provisioning server (offline)**: clone the public-only bundle staged by
      ``sddc gb10 serve`` (carries only the published orphan + tags), then
      re-point ``origin`` from the throwaway ``/tmp/*.bundle`` path to the public
      URL and check out the latest (local, public-only) tag - no network needed.
    - **No provisioning server (dev/direct)**: clone the public repo directly.

    An existing clone is refreshed (re-cloned) when a provisioning server is set,
    so a re-run picks up release changes; without one it's left untouched to
    preserve local work. The gitignored ``.venv`` is rebuilt (--clear) in the
    venv step regardless, so wiping the checkout here is harmless.
    """
    public_url = public_repo_url(name)
    exists = local_path.exists() and (local_path / ".git").exists()
    if exists and not provisioning_server:
        click.echo(f"  {name}: already present at {local_path} (no provisioning server - leaving as-is)")
        return local_path
    if exists:
        click.echo(f"  {name}: refreshing existing clone ...")
        shutil.rmtree(local_path)

    if provisioning_server:
        bundle_url = f"{provisioning_server}/repos/{name}.bundle"
        click.echo(f"  Fetching {name} public bundle from {bundle_url} ...")
        import urllib.request

        bundle_path = Path(f"/tmp/{name}.bundle")
        try:
            urllib.request.urlretrieve(bundle_url, bundle_path)  # noqa: S310
        except Exception as e:
            raise SddcError(f"Failed to fetch {name} bundle: {e}") from e
        subprocess.run(["git", "clone", str(bundle_path), str(local_path)], check=True, timeout=120)
        bundle_path.unlink(missing_ok=True)
        # The bundle clone's origin is the now-deleted /tmp path; re-point it at
        # the public repo so future upgrades fetch over the network. Tags are
        # already local (public-only seed), so check out offline.
        set_origin_to_public(local_path, name)
        tag = checkout_latest_tag(local_path, fetch=False)
    else:
        click.echo(f"  Cloning {name} from public GitHub ({public_url}) ...")
        subprocess.run(["git", "clone", public_url, str(local_path)], check=True, timeout=300)
        tag = checkout_latest_tag(local_path, fetch=False)

    click.secho(f"  {name}: ready at {local_path} (release {tag}, origin={public_url})", fg="green")
    return local_path


def _mise_data_dir(manifest: dict) -> str:
    """Derive MISE_DATA_DIR from the manifest's mise.install_path.

    install_path is ``<MISE_DATA_DIR>/installs/python/<version>`` - strip the
    three trailing components to recover the data dir. Falls back to the mise
    default when the manifest has no contract.
    """
    install_path = (manifest.get("mise") or {}).get("install_path")
    if not install_path:
        return "/opt/mise"
    return str(Path(install_path).parent.parent.parent)


def _ensure_mise_python(manifest: dict, provisioning_server: str | None) -> None:
    """Install the staged EXACT python into mise's tree (offline) before bootstrap.

    bootstrap.sh runs `mise install`, which fetches from GitHub and fails on an
    air-gapped box - and mise.toml pins an exact patch that a stray
    `mise install` may not have produced. So extract the provisioning server's
    prepared, relocatable python tree into the manifest install_path; then
    `mise install` finds the pin satisfied and never touches the network. Also
    drop the deterministic /usr/local/bin/python<minor> symlink. Idempotent.
    """
    mise = manifest.get("mise") or {}
    install_path = mise.get("install_path")
    tar_name = mise.get("tar")
    interpreter = mise.get("interpreter")
    tar_sha = mise.get("tar_sha256")
    if not (install_path and tar_name and interpreter):
        click.secho("  manifest has no mise contract - skipping prepared-python install.", fg="yellow")
        return
    if Path(install_path, "bin").is_dir():
        click.secho(f"  mise python already present at {install_path} - skip.", fg="green")
        return
    if not provisioning_server:
        raise SddcError(f"mise python missing at {install_path} and no --provisioning-server to fetch it")

    from sddc.net import resumable_download

    url = f"{provisioning_server}/mise/{tar_name}"
    tmp = Path(f"/tmp/{tar_name}")
    click.echo(f"  Fetching prepared python from {url} ...")
    # Resumable + retrying, with the manifest's pinned digest as a hard gate.
    ok, detail = resumable_download(url, tmp, label="staged python", sha256=tar_sha, max_time=600)
    if not ok:
        raise SddcError(f"failed to fetch staged python from {url}: {detail}")
    parent = str(Path(install_path).parent)  # <data>/installs/python
    subprocess.run(["sudo", "mkdir", "-p", parent], check=True, timeout=30)
    click.echo(f"  Extracting python tree → {parent}/ ...")
    r = subprocess.run(["sudo", "tar", "-C", parent, "-xf", str(tmp)], timeout=600, check=False)
    tmp.unlink(missing_ok=True)
    if r.returncode != 0 or not Path(install_path, "bin").is_dir():
        raise SddcError(f"extracting staged python to {install_path} failed")
    version = str(mise.get("python_version", ""))
    if version:
        minor = ".".join(version.split(".")[:2])
        subprocess.run(["sudo", "ln", "-sf", interpreter, f"/usr/local/bin/python{minor}"], check=False, timeout=15)
    click.secho(f"  mise python installed at {install_path} (offline).", fg="green")


def _run_bootstrap_prepare_only(ms_root: Path, target_py: str, manifest: dict) -> None:
    """Run meeting-scribe/bootstrap.sh --prepare-only (system config: TLS, WiFi,
    sudoers, systemd units).

    bootstrap.sh requires EUID 0 (it edits system files) and reads SUDO_USER to
    drop back to the invoking account via ``as_user`` for correct file
    ownership. onboard runs as a NOPASSWD-sudo account (delladmin), so escalate
    via ``sudo`` - which sets SUDO_USER to the invoking user automatically.
    Running it as the plain user (no sudo) makes bootstrap bail with "requires
    root". ``--prepare-only`` exits before the venv/pip/models phase, so
    target_py isn't consumed here - onboard builds the venvs itself next.

    Forces the offline mise posture: MISE_DATA_DIR points at the tree we just
    populated, and MISE_OFFLINE=1 stops mise's `install`/self-update from hitting
    the network (the pin is already satisfied locally).
    """
    bootstrap = ms_root / "bootstrap.sh"
    if not bootstrap.exists():
        raise SddcError(f"bootstrap.sh not found at {bootstrap}")
    env = dict(os.environ)
    env.setdefault("SDDC_TARGET_PYTHON", target_py)
    env["MISE_OFFLINE"] = "1"
    env["MISE_DATA_DIR"] = _mise_data_dir(manifest)
    # sudo drops env by default; pass the mise vars through explicitly.
    sudo_env = ["MISE_OFFLINE=1", f"MISE_DATA_DIR={env['MISE_DATA_DIR']}", f"SDDC_TARGET_PYTHON={target_py}"]
    result = subprocess.run(
        ["sudo", *sudo_env, "bash", str(bootstrap), "--prepare-only"], timeout=600, check=False, env=env
    )
    if result.returncode != 0:
        raise SddcError(f"bootstrap.sh --prepare-only failed (exit {result.returncode})")
    click.secho("  System configuration complete.", fg="green")


def _setup_venvs(
    ms_root: Path,
    autosre_root: Path,
    provisioning_server: str | None,
    target_py: str,
) -> None:
    """Create venvs against the target python and editable-install each repo.

    Installs lockfile deps entirely offline from the provisioning wheelhouse
    (--no-index), then editable-installs the repo's own package from the clone so
    PROJECT_ROOT and repo-relative assets/units resolve correctly. A post-install
    smoke gate asserts each entrypoint runs.
    """
    from urllib.parse import urlsplit

    pybin = _resolve_python(target_py)
    find_links = f"{provisioning_server}/wheels/" if provisioning_server else None
    # The wheelhouse is served over plain HTTP on the isolated provisioning LAN.
    # pip silently ignores untrusted-HTTP find-links (→ "no matching distribution")
    # unless the host is explicitly whitelisted with --trusted-host.
    offline = (
        ["--no-index", f"--find-links={find_links}", "--trusted-host", urlsplit(provisioning_server).hostname or ""]
        if find_links
        else []
    )

    for repo_root, label, binary in (
        (ms_root, "meeting-scribe", "meeting-scribe"),
        (autosre_root, "autosre", "autosre"),
    ):
        venv = repo_root / ".venv"
        pip = venv / "bin" / "pip"
        click.echo(f"  {label}: creating venv (python{target_py}) ...")
        # --clear so a re-run (or a venv left by an earlier interpreter) is
        # rebuilt cleanly against the resolved python - never a mixed-ABI venv.
        subprocess.run([pybin, "-m", "venv", "--clear", str(venv)], check=True, timeout=120)

        base = [str(pip), "install"]
        subprocess.run([*base, *offline, "--upgrade", "pip"], check=True, timeout=300)

        lock = repo_root / "requirements.lock"
        if lock.exists():
            click.echo(f"  {label}: installing lockfile deps ...")
            subprocess.run([*base, *offline, "-r", str(lock)], check=True, timeout=900)

        # Install the repo's OWN package EDITABLE from the clone - never from the
        # staged wheel. meeting-scribe and autosre are repo-rooted apps:
        # PROJECT_ROOT, static assets, templates, bootstrap.sh, and the host
        # systemd units all resolve relative to the clone. A wheel install lands
        # the package in site-packages and breaks PROJECT_ROOT - install-service
        # then computed a bogus `.venv/lib/pythonX/.venv/bin/meeting-scribe`.
        # Editable keeps the clone as the package root. Deps already came from the
        # offline wheelhouse (lockfile above; lockless repos resolve here). The
        # build backend (hatchling) is staged in the wheelhouse, so editable
        # build-isolation works offline via the same --no-index/--find-links.
        no_deps = ["--no-deps"] if lock.exists() else []
        click.echo(f"  {label}: editable install from clone ...")
        subprocess.run([*base, *offline, *no_deps, "-e", str(repo_root)], check=True, timeout=600)

        subprocess.run([str(pip), "check"], check=False, timeout=120)

        # Smoke gate: the entrypoint MUST be runnable before downstream steps.
        entry = venv / "bin" / binary
        if not entry.exists():
            raise SddcError(f"{binary} entrypoint missing after install - wheel staging is broken ({entry})")
        ver = subprocess.run([str(entry), "--version"], capture_output=True, text=True, timeout=60, check=False)
        if ver.returncode != 0:
            raise SddcError(f"{binary} --version failed after install: {ver.stderr[:200]}")
        click.secho(f"  {label}: venv ready ({binary} runnable).", fg="green")


def _run_autosre_k3s_enable() -> None:
    """Run `autosre k3s enable`: health-gate the pinned vLLM + restart clients."""
    autosre = shutil.which("autosre")
    if not autosre:
        venv_autosre = Path.home() / "autosre" / ".venv" / "bin" / "autosre"
        if venv_autosre.exists():
            autosre = str(venv_autosre)
    if not autosre:
        raise SddcError("autosre CLI not found - make sure autosre venv was created in step 7")
    click.echo(f"  $ {autosre} k3s enable")
    result = subprocess.run([autosre, "k3s", "enable"], timeout=120, check=False)
    if result.returncode != 0:
        raise SddcError(f"`autosre k3s enable` failed (exit {result.returncode})")


def _run_final_validation() -> None:
    """Run `meeting-scribe validate --customer-flow` against k3s backends."""
    ms_cli = shutil.which("meeting-scribe")
    if not ms_cli:
        venv_ms = Path.home() / "meetingscribe" / ".venv" / "bin" / "meeting-scribe"
        if venv_ms.exists():
            ms_cli = str(venv_ms)
    if not ms_cli:
        raise SddcError("meeting-scribe CLI not found after venv setup - cannot validate")
    click.echo(f"  $ {ms_cli} validate --customer-flow")
    result = subprocess.run([ms_cli, "validate", "--customer-flow"], timeout=300, check=False)
    if result.returncode != 0:
        raise SddcError("`meeting-scribe validate --customer-flow` failed. Check pod logs with `sddc k3s status`.")
    click.secho("  Validation passed.", fg="green")
