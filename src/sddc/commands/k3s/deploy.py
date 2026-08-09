"""sddc k3s deploy - helm install/upgrade meeting-scribe and/or autosre stacks."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import click

from sddc.commands.k3s import registry
from sddc.commands.k3s._checks import _check_nvidia_driver
from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _aidp_helm_chart_path,
    _autosre_helm_chart_path,
    _autoswe_helm_chart_path,
    _crictl_image_exists,
    _env_for_kubeconfig,
    _helm_chart_path,
    _helm_install_chart,
    _imagegen_helm_chart_path,
    _k3s_ctr_pull,
    _repo_wiki_helm_chart_path,
    _sudo_if_needed,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


def _assert_gpu_driver_baseline() -> None:
    """Hard-block a GPU-stack deploy when the NVIDIA driver is below the baseline.

    The fix (``sddc gb10 firmware apply``) is resolvable for root because
    host-setup symlinks ``sddc`` into /usr/local/bin."""
    ok, detail = _check_nvidia_driver()
    if not ok:
        raise SddcError(
            f"NVIDIA driver does not meet the baseline: {detail}.\n"
            f"  The FP8 vLLM stack will CrashLoopBackOff on a driver below the baseline.\n"
            f"  Fix: sddc gb10 firmware apply  (may require a reboot),\n"
            f"  or: sddc gb10 remediate --component driver"
        )


_AUTOSRE_NS = "autosre"
_AUTOSRE_RELEASE = "autosre"
_AUTOSWE_NS = "autoswe"
_AUTOSWE_RELEASE = "autoswe"
_REPO_WIKI_NS = "repo-wiki"
_REPO_WIKI_RELEASE = "repo-wiki"
_REPO_WIKI_IMAGE = "docker.io/library/nginx:1.27-alpine"
_IMAGEGEN_NS = "imagegen"
_IMAGEGEN_RELEASE = "imagegen"
_AIDP_NS = "aidp"
_AIDP_RELEASE = "aidp"
# Releases that `--stack all` must NEVER deploy (but which CAN be deployed
# explicitly via `--stack <name>`):
#   * gb10-provision needs lanIface/lanIp/nodeName values only `sddc gb10 serve
#     up` computes (after the LAN isolation preflight).
#   * imagegen is GPU-exclusive (it scales vLLM + scribe to 0), so it must only
#     come up through `sddc imagegen up`, never as part of a general deploy.
#   * splatfarm is a GPU-exclusive, profile-specific pod (GB10/amd-gaming/cloud)
#     deployed via `sddc splatfarm up --profile <p>`; it must never come up as
#     part of a general `--stack all`.
#   * aidp is GPU-exclusive (its mode pauses meeting-scribe and reprofiles the
#     autosre vLLM), installed dormant and activated only by `sddc k3s mode aidp`.
_SKIP_IN_STACK_ALL = {"gb10-provision", "imagegen", "splatfarm", "aidp"}


@k3s.command()
@click.option(
    "--values-file",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Path to custom Helm values file.",
)
@click.option(
    "--wait-timeout",
    default=300,
    show_default=True,
    type=int,
    help="Helm --wait timeout in seconds.",
)
@click.option(
    "--demo",
    is_flag=True,
    help="Deploy meeting-scribe with values-demo.yaml (injects demo bugs).",
)
@click.option(
    "--stack",
    type=click.Choice(
        ["meeting-scribe", "autosre", "autoswe", "repo-wiki", "imagegen", "splatfarm", "aidp", "all"],
        case_sensitive=False,
    ),
    default="meeting-scribe",
    show_default=True,
    help="Which stack to deploy.",
)
@click.option(
    "--profile",
    type=click.Choice(["local", "cloud", "gb10", "amd"], case_sensitive=False),
    default="local",
    show_default=True,
    help="Deploy profile. splatfarm: local|cloud|gb10. aidp: gb10 (default) or "
    "amd (amd-gaming production, rebased pins + values-amdgaming.yaml).",
)
@click.option(
    "--enable-diarization",
    is_flag=True,
    help="Enable pyannote speaker diarization (requires HF_TOKEN env var).",
)
def deploy(
    values_file: Path | None,
    wait_timeout: int,
    demo: bool,
    stack: str,
    profile: str,
    enable_diarization: bool,
) -> None:
    """Deploy meeting-scribe, autosre, and/or autoswe via Helm.

    \b
    --stack meeting-scribe Deploy only meeting-scribe backends (default)
    --stack autosre Deploy only autosre (vLLM + proxy + browser + dropbox pair)
    --stack autoswe Deploy only autoswe (journey-server)
    --stack repo-wiki Deploy only the fleet code-wiki (nginx, host port 4321)
    --stack imagegen Deploy the SwarmUI image-gen pod, dormant at replicas 0
                     (brought up GPU-exclusively by `sddc imagegen up`)
    --stack aidp Deploy the AI Data Platform demo stack, dormant at replicas 0
                 (activated GPU-exclusively by `sddc k3s mode aidp`)
    --stack all Deploy all stacks sequentially (excludes imagegen + aidp + gb10-provision)

    After deployment, run:
      sddc k3s enable           - cut over meeting-scribe to k3s ClusterIPs
      autosre k3s enable        - cut over autosre host clients to ClusterIPs
    """
    stacks = ["meeting-scribe", "autosre", "autoswe", "repo-wiki"] if stack == "all" else [stack]
    # The skip set excludes GPU-exclusive / specially-managed stacks from
    # `--stack all` ONLY; an explicit `--stack <name>` always deploys.
    if stack == "all":
        skipped = _SKIP_IN_STACK_ALL & set(stacks)
        for s in sorted(skipped):
            click.echo(f"Skipping {s} in `--stack all` - deploy it explicitly via its own command.")
        stacks = [s for s in stacks if s not in _SKIP_IN_STACK_ALL]

    # Gate the GPU stacks on the driver baseline BEFORE any helm wait: the FP8
    # vLLM stack CrashLoopBackOffs on a driver below the baseline, which would
    # otherwise surface only as an opaque helm timeout. This mirrors the gate in
    # `meeting-scribe k3s deploy` so neither deploy surface can crashloop on a
    # stale driver.
    if any(s in ("meeting-scribe", "autosre", "aidp") for s in stacks):
        _assert_gpu_driver_baseline()

    for s in stacks:
        if s == "meeting-scribe":
            _deploy_meeting_scribe(values_file, wait_timeout, demo, enable_diarization)
        elif s == "autosre":
            _deploy_autosre(wait_timeout)
        elif s == "autoswe":
            _deploy_autoswe(wait_timeout)
        elif s == "repo-wiki":
            _deploy_repo_wiki(wait_timeout)
        elif s == "imagegen":
            _deploy_imagegen(wait_timeout)
        elif s == "aidp":
            _deploy_aidp(wait_timeout, profile)
        elif s == "splatfarm":
            # Delegate to the splatfarm group's shared deploy so `--stack splatfarm`
            # and `sddc splatfarm up` install identically.
            from sddc.commands.splatfarm._core import deploy_splatfarm

            deploy_splatfarm(profile, wait_timeout)


def _deploy_meeting_scribe(
    values_file: Path | None,
    wait_timeout: int,
    demo: bool,
    enable_diarization: bool,
) -> None:
    chart_path = _helm_chart_path()
    if not chart_path.exists():
        raise SddcError(f"Helm chart not found: {chart_path}. Run `sddc k3s install` first.")

    vals = values_file
    if demo and not vals:
        demo_vals = chart_path.parent / "values-demo.yaml"
        if demo_vals.exists():
            vals = demo_vals
        else:
            click.echo("  NOTE: --demo specified but values-demo.yaml not found.")

    extra_set: list[str] = []
    hf_values_path: Path | None = None
    if enable_diarization:
        hf_token = os.environ.get("HF_TOKEN", "")
        if not hf_token:
            raise SddcError(
                "--enable-diarization requires HF_TOKEN env var (HuggingFace token with pyannote EULA accepted)."
            )
        # Pass the token via a mode-0600 values file, never `--set` on argv:
        # --set would expose the secret in `ps`, /proc, and any logging of the
        # helm subprocess. mkstemp creates the file 0600-only by default.
        fd, tmp = tempfile.mkstemp(prefix="ms-hf-", suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            f.write(f"huggingface:\n  token: {json.dumps(hf_token)}\n")
        hf_values_path = Path(tmp)
        extra_set += ["--set", "pyannote.enabled=true", "--values", str(hf_values_path)]

    click.secho("\n=== Deploying meeting-scribe ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {K3S_NAMESPACE}")

    _reconcile_cluster_ip_pins(K3S_NAMESPACE)

    try:
        ok, detail = _helm_install_chart(
            release=K3S_RELEASE,
            chart_path=str(chart_path),
            namespace=K3S_NAMESPACE,
            values_file=str(vals) if vals else None,
            wait_timeout=wait_timeout,
            extra_args=extra_set,
        )
    finally:
        # Delete the HF token values file the moment helm returns (success or
        # failure) - it never outlives the subprocess that consumes it.
        if hf_values_path is not None:
            hf_values_path.unlink(missing_ok=True)
    if not ok:
        raise SddcError(f"Helm deploy failed (meeting-scribe): {detail[:500]}")

    click.echo(f"Helm deploy OK: {detail[:200]}")
    click.echo("Waiting for meeting-scribe pods ...")
    _wait_for_pods(K3S_NAMESPACE, wait_timeout)
    click.secho("meeting-scribe deploy complete.", fg="green")


def _deploy_autosre(wait_timeout: int) -> None:
    chart_path = _autosre_helm_chart_path()
    if not chart_path.exists():
        raise SddcError(
            f"autosre Helm chart not found: {chart_path}. Clone the autosre repo to ~/autosre or repos/auto-sre first."
        )

    # Pod securityContext must run as the OPERATOR's actual uid so the hostPath
    # mounts (/data/autosre, /data/dropbox) are writable. The chart defaults to
    # 1000, but a fresh delladmin gets a dynamic uid - so derive it at deploy
    # time. onboard runs `sddc k3s deploy` AS the operator, so os.getuid() is
    # correct; SDDC_OPERATOR_UID overrides for non-operator invocations.
    _uid_env = os.environ.get("SDDC_OPERATOR_UID")
    uid = int(_uid_env) if _uid_env else os.getuid()
    uid_set = [
        "--set",
        f"proxy.runAsUser={uid}",
        "--set",
        f"proxy.runAsGroup={uid}",
        "--set",
        f"proxy.fsGroup={uid}",
        "--set",
        f"dropbox.runAsUser={uid}",
        "--set",
        f"dropbox.runAsGroup={uid}",
        "--set",
        f"dropbox.fsGroup={uid}",
    ]

    # Inject the vLLM priority-preemption monkeypatch from its single source -
    # no duplicated copy in the chart. `--set-file` streams the .py content into
    # the values; the chart's ConfigMap drops it into the pod where a .pth
    # auto-imports it at interpreter start. Without it, --scheduling-policy=
    # priority only reorders the WAITING queue and live translation (priority -10)
    # gets starved behind long coder requests (priority 10) instead of preempting.
    preempt_py = chart_path.parent.parent / "autosre" / "backends" / "vllm_priority_preempt.py"
    if preempt_py.exists():
        uid_set += ["--set-file", f"vllm.preempt.patchPy={preempt_py}"]
    else:
        click.secho(
            f"  WARNING: preempt patch not found at {preempt_py} - vLLM priority preemption stays OFF",
            fg="yellow",
        )

    click.secho("\n=== Deploying autosre ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_AUTOSRE_NS}")
    click.echo(f"Operator uid (pod runAsUser): {uid}")

    _reconcile_cluster_ip_pins(_AUTOSRE_NS)

    ok, detail = _helm_install_chart(
        release=_AUTOSRE_RELEASE,
        chart_path=str(chart_path),
        namespace=_AUTOSRE_NS,
        values_file=None,
        wait_timeout=wait_timeout,
        extra_args=uid_set,
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (autosre): {detail[:500]}")

    click.echo(f"Helm deploy OK: {detail[:200]}")
    click.echo("Waiting for autosre pods ...")
    _wait_for_pods(_AUTOSRE_NS, wait_timeout)
    click.secho("autosre deploy complete.", fg="green")
    click.echo("\nRun `autosre k3s enable` to cut over host clients to ClusterIPs.")


def _deploy_autoswe(wait_timeout: int) -> None:
    chart_path = _autoswe_helm_chart_path()
    if not chart_path.exists():
        raise SddcError(
            f"autoswe Helm chart not found: {chart_path}. Clone the autoswe repo to ~/autoswe or repos/autoswe first."
        )

    click.secho("\n=== Deploying autoswe ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_AUTOSWE_NS}")

    ok, detail = _helm_install_chart(
        release=_AUTOSWE_RELEASE,
        chart_path=str(chart_path),
        namespace=_AUTOSWE_NS,
        values_file=None,
        wait_timeout=wait_timeout,
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (autoswe): {detail[:500]}")

    click.echo(f"Helm deploy OK: {detail[:200]}")
    click.echo("Waiting for autoswe pods ...")
    _wait_for_pods(_AUTOSWE_NS, wait_timeout)
    click.secho("autoswe deploy complete.", fg="green")


def _deploy_repo_wiki(wait_timeout: int) -> None:
    """Deploy the always-on fleet wiki (nginx serving /data/repo-wiki/current).

    Imports the nginx image first (fail early on an air-gapped box) then installs
    the bundled chart, pointing the hostPath at the resolved serve dir. The site
    itself is built by `sddc repo wiki deploy` / `regen`; the pod is Ready as soon
    as nginx is up (the /healthz probe does not require a published site)."""
    from sddc.commands.repo_wiki import paths as wiki_paths

    chart_path = _repo_wiki_helm_chart_path()
    if not (chart_path / "Chart.yaml").exists():
        raise SddcError(f"repo-wiki Helm chart not found: {chart_path}.")

    if not _crictl_image_exists(_REPO_WIKI_IMAGE):
        click.echo(f"Importing {_REPO_WIKI_IMAGE} ...")
        ok, detail = _k3s_ctr_pull(_REPO_WIKI_IMAGE)
        if not ok:
            raise SddcError(
                f"failed to import {_REPO_WIKI_IMAGE} (needed by repo-wiki): {detail[:300]}. "
                "Pre-stage it via `sddc k3s import-images` on a connected step."
            )

    serve = str(wiki_paths.serve_dir())
    click.secho("\n=== Deploying repo-wiki ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_REPO_WIKI_NS}")
    click.echo(f"Serve hostPath: {serve}")

    ok, detail = _helm_install_chart(
        release=_REPO_WIKI_RELEASE,
        chart_path=str(chart_path),
        namespace=_REPO_WIKI_NS,
        values_file=None,
        wait_timeout=wait_timeout,
        extra_args=["--set", f"serveHostPath={serve}"],
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (repo-wiki): {detail[:500]}")

    click.echo(f"Helm deploy OK: {detail[:200]}")
    click.echo("Waiting for repo-wiki pods ...")
    _wait_for_pods(_REPO_WIKI_NS, wait_timeout)
    click.secho("repo-wiki deploy complete. Site: http://<gb10>:4321/", fg="green")


def _deploy_imagegen(wait_timeout: int) -> None:
    """Deploy the SwarmUI image-gen chart DORMANT (replicas 0).

    The pod is GPU-exclusive, so it is never started here: `sddc imagegen up`
    vacates the GPU (scribe + vLLM to 0) and only then scales this to 1. Because
    the Deployment starts at 0 replicas, we must NOT wait for a Running pod (the
    generic `_wait_for_pods` waiter treats an empty namespace as "still waiting"
    and would hang forever); instead we verify the Deployment exists at
    spec.replicas=0 and return.
    """
    chart_path = _imagegen_helm_chart_path()
    if not (chart_path / "Chart.yaml").exists():
        raise SddcError(f"imagegen Helm chart not found: {chart_path}.")

    # Run the pod as the OPERATOR's uid so the /data/imagegen hostPath mounts are
    # writable (a fresh delladmin box has a dynamic uid, not 1000). os.getuid() is
    # correct when this runs as the operator; SDDC_OPERATOR_UID overrides.
    _uid_env = os.environ.get("SDDC_OPERATOR_UID")
    uid = int(_uid_env) if _uid_env else os.getuid()

    click.secho("\n=== Deploying imagegen (dormant, replicas 0) ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_IMAGEGEN_NS}")
    click.echo(f"Operator uid (pod runAsUser): {uid}")

    ok, detail = _helm_install_chart(
        release=_IMAGEGEN_RELEASE,
        chart_path=str(chart_path),
        namespace=_IMAGEGEN_NS,
        values_file=None,
        wait_timeout=wait_timeout,
        extra_args=[
            "--set",
            "replicaCount=0",
            "--set",
            f"runAsUser={uid}",
            "--set",
            f"runAsGroup={uid}",
            "--set",
            f"fsGroup={uid}",
        ],
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (imagegen): {detail[:500]}")
    click.echo(f"Helm deploy OK: {detail[:200]}")

    # Zero-replica success path: confirm the Deployment is present at 0 replicas.
    result = subprocess.run(
        _sudo_if_needed(
            [
                "kubectl",
                "get",
                "deploy",
                _IMAGEGEN_RELEASE,
                "-n",
                _IMAGEGEN_NS,
                "-o",
                "jsonpath={.spec.replicas}",
            ]
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    replicas = result.stdout.strip()
    if result.returncode != 0 or replicas != "0":
        raise SddcError(
            f"imagegen Deployment not found at replicas=0 after install "
            f"(rc={result.returncode}, replicas={replicas!r})."
        )
    click.secho("imagegen deploy complete (dormant). Start it with `sddc imagegen up`.", fg="green")


_ARGO_CRD_OWNER_LABEL = "app.kubernetes.io/managed-by=aidp"
_ARGO_CRD_VERSION_ANNOTATION = "aidp.sddc.info/argo-version"
_ARGO_CRD_SENTINEL = "workflows.argoproj.io"


def _argo_version_tuple(tag: str) -> tuple[int, ...]:
    return tuple(int(p) for p in tag.lstrip("v").split(".") if p.isdigit())


def _ensure_argo_crds(chart_path: Path) -> None:
    """Install or upgrade the vendored Argo Workflows CRDs, with ownership checks.

    CRDs are cluster-scoped, so blindly applying them could clobber a foreign
    Argo install. The contract: the vendored files carry an aidp owner label
    plus a version annotation. Absent -> apply (take ownership). Present with
    our label at an older-or-equal version -> apply (idempotent upgrade).
    Present without our label, or newer than the vendored set -> refuse; a
    downgrade or a foreign owner is never ours to overwrite. helm also ships
    the same files in crds/ but only applies them on first install, which is
    why this preflight owns the upgrade path.
    """
    crds_dir = chart_path / "crds"
    if not crds_dir.is_dir():
        raise SddcError(f"vendored Argo CRDs not found: {crds_dir}")
    vendored = ""
    for f in sorted(crds_dir.glob("*.yaml")):
        for line in f.read_text().splitlines():
            if _ARGO_CRD_VERSION_ANNOTATION in line:
                vendored = line.split(":", 1)[1].strip().strip("'\"")
                break
        if vendored:
            break
    if not vendored:
        raise SddcError(f"vendored CRDs carry no {_ARGO_CRD_VERSION_ANNOTATION} annotation: {crds_dir}")

    result = subprocess.run(
        _sudo_if_needed(["kubectl", "get", "crd", _ARGO_CRD_SENTINEL, "-o", "json"]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if result.returncode == 0:
        meta = json.loads(result.stdout).get("metadata", {})
        labels = meta.get("labels", {})
        key, want = _ARGO_CRD_OWNER_LABEL.split("=", 1)
        if labels.get(key) != want:
            raise SddcError(
                f"Argo CRD {_ARGO_CRD_SENTINEL} exists but is not aidp-owned "
                f"(labels: {labels}). Another Argo install owns it; refusing to mutate. "
                "Remove that install or manage the CRDs there."
            )
        installed = meta.get("annotations", {}).get(_ARGO_CRD_VERSION_ANNOTATION, "v0.0.0")
        if _argo_version_tuple(installed) > _argo_version_tuple(vendored):
            click.echo(f"  Argo CRDs at {installed} newer than vendored {vendored}; leaving them alone.")
            return
    apply = subprocess.run(
        _sudo_if_needed(["kubectl", "apply", "--server-side", "-f", str(crds_dir)]),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if apply.returncode != 0:
        raise SddcError(f"Argo CRD apply failed: {apply.stderr.strip()[:400]}")
    click.echo(f"  Argo CRDs at {vendored} (aidp-owned).")


# aidp deploy profile -> values overlay (relative to the aidp chart dir). gb10
# uses the base values (dormant, GB10 pins); amd (amd-gaming production) adds the
# rebased-pin overlay. The shared --profile default "local" and splatfarm's
# "cloud" carry no aidp meaning, so they resolve to the gb10 default; amd is
# opt-in via `--profile amd`.
AIDP_PROFILE_VALUES: dict[str, str | None] = {"gb10": None, "amd": "values-amdgaming.yaml"}


def _resolve_aidp_profile(profile: str) -> str:
    p = (profile or "").lower()
    if p in AIDP_PROFILE_VALUES:
        return p
    if p in ("local", "cloud"):
        return "gb10"
    raise SddcError(f"unknown aidp profile {profile!r}; expected one of {sorted(AIDP_PROFILE_VALUES)}.")


def _aidp_values_file(chart_path: Path, profile: str) -> Path | None:
    overlay = AIDP_PROFILE_VALUES[profile]
    if overlay is None:
        return None
    path = chart_path / overlay
    if not path.exists():
        raise SddcError(f"aidp values overlay missing for profile {profile!r}: {path}")
    return path


def _deploy_aidp(wait_timeout: int, profile: str = "gb10") -> None:
    """Deploy the AI Data Platform chart DORMANT (all replicas 0), profile-aware.

    Same contract as imagegen: the stack is GPU-exclusive, so nothing starts
    here. `sddc k3s mode aidp` (GB10) or `sddc aidp up` (amd-gaming) scales the
    Deployments up later. The generic pod waiter would hang forever on an
    all-dormant namespace, so this verifies every Deployment sits at
    spec.replicas=0 instead.

    Profiles:
      gb10  base values; ClusterIP pins on the GB10 base (10.96.0.x); the UI
            token is the box appliance password (Service Tag -> PIN).
      amd   values-amdgaming.yaml (rebased pins for amd-gaming's service CIDR);
            the UI token is minted + stored in the aidp-ui-token Secret, reused
            on redeploy, never rotated.
    """
    eff = _resolve_aidp_profile(profile)
    chart_path = _aidp_helm_chart_path()
    if not (chart_path / "Chart.yaml").exists():
        raise SddcError(f"aidp Helm chart not found: {chart_path}.")
    values_file = _aidp_values_file(chart_path, eff)

    click.secho(f"\n=== Deploying aidp ({eff} profile, dormant, replicas 0) ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_AIDP_NS}")
    click.echo(f"Values: {values_file if values_file else '(base values.yaml)'}")

    _ensure_argo_crds(chart_path)

    # Rebase the pins onto the LIVE service CIDR (10.96.0 on the GB10, 10.43.0 on
    # amd-gaming) and hard-preflight them before any helm mutation.
    base = registry.detect_pin_base()
    aidp_pins = registry.aidp_pins_for_base(base)
    registry.validate_pins(_AIDP_NS, aidp_pins)
    # gb10 also self-heals drifted pins (delete + let helm re-pin); on amd the
    # chart owns the rebased pins and validate_pins is the guard, so the gb10
    # reconcile (which uses the 10.96.0 static table) must NOT run there.
    if eff == "gb10":
        _reconcile_cluster_ip_pins(_AIDP_NS)

    if eff == "gb10":
        # The console credential is the box-tied appliance password (Service Tag
        # -> PIN, the same DellMeetingAdmin<pin> every other surface on this box
        # uses), injected here so the chart never carries a committed token and
        # every GB10 gets its own value with zero manual steps. Never echoed.
        from sddc.tools.appliance_identity import recovery_admin_password

        ui_token = recovery_admin_password()
    else:
        # amd-gaming: mint (or reuse) the token in the aidp-ui-token Secret, same
        # idempotency contract as splatfarm's viewer secret (never rotated).
        from sddc.commands.aidp import _core as aidp_core

        ui_token = aidp_core.ensure_ui_token()

    ok, detail = _helm_install_chart(
        release=_AIDP_RELEASE,
        chart_path=str(chart_path),
        namespace=_AIDP_NS,
        values_file=str(values_file) if values_file else None,
        wait_timeout=wait_timeout,
        extra_args=["--set", f"ui.token={ui_token}"],
    )
    if not ok:
        raise SddcError(f"Helm deploy failed (aidp): {detail[:500]}")
    click.echo(f"Helm deploy OK: {detail[:200]}")

    result = subprocess.run(
        _sudo_if_needed(
            [
                "kubectl",
                "get",
                "deploy",
                "-n",
                _AIDP_NS,
                "-o",
                "jsonpath={range .items[*]}{.metadata.name}={.spec.replicas} {end}",
            ]
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=_env_for_kubeconfig(),
    )
    entries = [e for e in result.stdout.strip().split() if e]
    nonzero = [e for e in entries if not e.endswith("=0")]
    if result.returncode != 0 or not entries or nonzero:
        raise SddcError(
            f"aidp Deployments not all dormant after install "
            f"(rc={result.returncode}, deployments={entries!r}, nonzero={nonzero!r})."
        )

    # Write the host-facing endpoints file (derived from the detected base) so the
    # host aidp CLI resolves the backends off the GB10 / on amd-gaming.
    from sddc.commands.aidp import _core as aidp_core

    try:
        path = aidp_core.write_endpoints_env(base)
        click.echo(f"Wrote {path} (base {base}).")
    except SddcError as e:
        click.secho(f"  NOTE: could not write endpoints.env: {e}", fg="yellow")

    activate = "sddc aidp up" if eff == "amd" else "sddc k3s mode aidp"
    click.secho(
        f"aidp deploy complete: {len(entries)} Deployments dormant. Activate with `{activate}`.",
        fg="green",
    )


def _reconcile_cluster_ip_pins(namespace: str) -> None:
    """Self-heal drifted ClusterIP pins + fail on collisions, before helm runs.

    ``spec.clusterIP`` is immutable, so a Service that exists with a non-pinned
    address can never be patched into compliance: delete it here and let the
    helm upgrade recreate it pinned (the chart sets the registry value). If a
    pin is instead held by a DIFFERENT service (a lower-band dynamic-allocation
    collision - rare, since allocation prefers the upper band, but possible),
    fail with the offender's name: deleting someone else's Service is not ours
    to do.
    """
    pins = registry.pins_for_namespace(namespace)
    if not pins:
        return

    result = subprocess.run(
        _sudo_if_needed(["kubectl", "get", "svc", "-A", "-o", "json"]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if result.returncode != 0:
        click.echo(f"  NOTE: could not list Services for pin reconcile: {result.stderr.strip()[:200]}")
        return
    try:
        items = json.loads(result.stdout).get("items", [])
    except json.JSONDecodeError:
        click.echo("  NOTE: unparseable Service list; skipping pin reconcile.")
        return

    ip_holder: dict[str, tuple[str, str]] = {}
    live_ip: dict[tuple[str, str], str] = {}
    for item in items:
        ns = item.get("metadata", {}).get("namespace", "")
        name = item.get("metadata", {}).get("name", "")
        ip = item.get("spec", {}).get("clusterIP", "")
        if ip and ip != "None":
            ip_holder[ip] = (ns, name)
            live_ip[(ns, name)] = ip

    for svc, (pin_ip, _port) in pins.items():
        holder = ip_holder.get(pin_ip)
        if holder is not None and holder != (namespace, svc):
            raise SddcError(
                f"pinned ClusterIP {pin_ip} (reserved for {namespace}/{svc}) is held by "
                f"{holder[0]}/{holder[1]} - a service-CIDR allocation collision. "
                f"Move or recreate that Service before deploying."
            )
        current = live_ip.get((namespace, svc))
        if current is not None and current != pin_ip:
            click.echo(f"  {namespace}/{svc}: ClusterIP {current} != pinned {pin_ip}; deleting so helm re-pins it ...")
            deleted = subprocess.run(
                _sudo_if_needed(["kubectl", "delete", "svc", svc, "-n", namespace]),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env=_env_for_kubeconfig(),
            )
            if deleted.returncode != 0:
                raise SddcError(f"failed to delete drifted Service {namespace}/{svc}: {deleted.stderr.strip()[:200]}")


def _wait_for_pods(namespace: str, timeout: int) -> None:
    """Wait for all pods in namespace to reach Running/Ready."""
    deadline = time.time() + timeout
    interval = 10

    while time.time() < deadline:
        try:
            result = subprocess.run(
                _sudo_if_needed(["kubectl", "get", "pods", "-n", namespace, "-o", "json"]),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if result.returncode != 0:
                time.sleep(interval)
                continue

            import json

            data = json.loads(result.stdout)
            items = data.get("items", [])
            if not items:
                click.echo("  (no pods found yet - waiting for Helm to create them)")
                time.sleep(interval)
                continue

            all_ready = True
            for pod in items:
                name = pod["metadata"]["name"]
                phase = pod.get("status", {}).get("phase", "Unknown")
                conditions = pod.get("status", {}).get("conditions", [])
                ready = phase == "Running" and any(
                    c.get("type") == "Ready" and c.get("status") == "True" for c in conditions
                )
                click.echo(f"  {name:50s} {'READY' if ready else phase}")
                if not ready:
                    all_ready = False

            if all_ready:
                click.echo("\nAll pods Ready.")
                return

        except subprocess.TimeoutExpired:
            pass
        except Exception as e:
            click.echo(f"  WARNING: pod check failed: {e}")

        time.sleep(interval)

    click.echo("\nWARNING: not all pods reached Ready state within timeout.")
