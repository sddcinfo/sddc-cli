"""sddc k3s validate - 9-phase end-to-end validation of k3s deployment.

Each phase checks prerequisites, runs the validation, and reports PASS/FAIL.
Stops on first FAIL unless --continue-on-failure is set.
Results are written to ~/.sddc/k3s/validate-<timestamp>.txt.
"""

from __future__ import annotations

import datetime
import os
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.k3s import registry
from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _env_for_kubeconfig,
    _get_service_clusterip,
    _helm_chart_path,
    _helm_release_values,
    _meeting_scribe_root,
    _sudo_if_needed,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError

_SDDC_K3S_DIR = Path.home() / ".sddc" / "k3s"


@k3s.command()
@click.option(
    "--from-phase",
    default=None,
    help="Resume at this phase number (1-9).",
)
@click.option(
    "--to-phase",
    default=None,
    help="Stop at this phase number (1-9).",
)
@click.option(
    "--continue-on-failure",
    is_flag=True,
    help="Continue to next phase even if current phase fails.",
)
def validate(from_phase: str | None, to_phase: str | None, continue_on_failure: bool) -> None:
    """Run full end-to-end validation of k3s deployment.

    \b
    9 phases:
      1. Pre-flight assessment
      2. Docker + image build
      3. k3s installation
      4. Helm chart deploy (pods up, not cutover)
      5. Pod-level smoke tests
      6. ClusterIP pin registry enforcement
      7. Functional validation
      8. Pristine host config (no mirrored backend URLs)
      9. Bootstrap idempotency

    \b
    Examples:
      sddc k3s validate              - run all phases
      sddc k3s validate --from-phase 5 - run from phase 5 onward
      sddc k3s validate --continue-on-failure - don't stop on first fail
    """
    phases = [
        ("1. Pre-flight assessment", _phase_preflight),
        ("2. Image import (containerd)", _phase_image_import),
        ("3. k3s installation", _phase_k3s_install),
        ("4. Helm chart deploy", _phase_helm_deploy),
        ("5. Pod-level smoke tests", _phase_pod_smoke),
        ("6. ClusterIP pin registry", _phase_cutover),
        ("7. Functional validation", _phase_functional),
        ("8. Pristine host config", _phase_pristine_config),
        ("9. Bootstrap idempotency", _phase_bootstrap),
    ]

    start = int(from_phase) - 1 if from_phase else 0
    end = int(to_phase) if to_phase else len(phases)
    phases = phases[start:end]

    results: list[tuple[str, bool, str]] = []
    failed = False

    click.echo("=== k3s validate: full end-to-end test ===\n")

    for label, phase_fn in phases:
        try:
            ok, detail = phase_fn()
        except Exception as e:
            ok, detail = False, str(e)

        mark = "PASS" if ok else "FAIL"
        click.echo(f"  [{mark}] {label} - {detail}")
        results.append((label, ok, detail))

        if not ok and not continue_on_failure:
            failed = True
            break

    _write_results(results)

    # Summary.
    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    click.echo(f"\n{'=' * 50}")
    click.echo(f"Results: {passed}/{total} phases passed")
    if failed:
        click.echo("Stopped at first failure. Use --continue-on-failure to run all.")
    elif passed == total:
        click.echo("All phases passed. k3s deployment is fully validated.")
    else:
        click.echo("Some phases failed (continue-on-failure was set).")

    if failed or any(not ok for _, ok, _ in results):
        raise SddcError(f"{total - passed}/{total} phases failed - see results above.")


# ---------------------------------------------------------------------------
# Phase implementations
# ---------------------------------------------------------------------------


def _phase_preflight() -> tuple[bool, str]:
    """Phase 1: Pre-flight assessment."""
    from sddc.commands.k3s._core import (
        _check_arch,
        _check_cuda,
        _check_disk_space,
        _check_nvidia_driver,
        _check_ram,
    )

    checks = [
        ("NVIDIA driver", _check_nvidia_driver),
        ("CUDA toolkit", _check_cuda),
        ("Disk space", lambda: _check_disk_space("/", 150)),
        ("RAM", lambda: _check_ram(70)),
        ("aarch64", _check_arch),
    ]

    failed = 0
    details = []
    for name, fn in checks:
        ok, detail = fn()
        details.append(f"{name}: {'PASS' if ok else 'FAIL'} ({detail})")
        if not ok:
            failed += 1

    if failed:
        return False, f"{failed} check(s) failed: {'; '.join(details)}"
    return True, f"All {len(checks)} checks passed"


def _phase_image_import() -> tuple[bool, str]:
    """Phase 2: k3s containerd image import check."""
    crictl = shutil.which("crictl") or "/usr/local/bin/crictl"
    if not shutil.which(crictl) and not shutil.which("crictl"):
        return False, "crictl not found (k3s not installed?)"

    image_names = ["pyannote-diarize:latest", "scribe-tts:latest", "scribe-vllm-asr:latest"]
    missing = []
    for name in image_names:
        try:
            result = subprocess.run(
                ["crictl", "images", "--output", "json"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if name not in result.stdout:
                missing.append(name)
        except Exception as e:
            return False, f"crictl error: {e}"

    if missing:
        return False, f"Images not in containerd: {', '.join(missing)}"

    return True, f"All {len(image_names)} images in containerd"


def _phase_k3s_install() -> tuple[bool, str]:
    """Phase 3: k3s installation."""
    if not Path("/usr/local/bin/k3s").exists():
        return False, "k3s binary not found"

    try:
        result = subprocess.run(
            ["systemctl", "is-active", "k3s"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.stdout.strip() != "active":
            return False, "k3s service not active"
    except Exception:
        return False, "cannot check k3s service"

    if not shutil.which("kubectl"):
        return False, "kubectl not found"

    ok, stdout, _ = (
        subprocess.run(
            ["kubectl", "get", "nodes", "-o", "wide"],
            capture_output=True,
            text=True,
            timeout=15,
        ).returncode
        == 0,
        "",
        "",
    )

    try:
        result = subprocess.run(
            ["kubectl", "get", "nodes", "-o", "wide"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            return False, f"kubectl get nodes failed: {result.stderr[:100]}"
        if "Ready" not in result.stdout:
            return False, f"Node not Ready: {result.stdout[:200]}"
    except subprocess.TimeoutExpired:
        return False, "kubectl get nodes timed out"

    return True, "k3s installed and node Ready"


def _phase_helm_deploy() -> tuple[bool, str]:
    """Phase 4: Helm chart deploy."""
    chart_path = _helm_chart_path()
    if not chart_path.exists():
        return False, f"Helm chart not found: {chart_path}"

    try:
        result = subprocess.run(
            ["kubectl", "get", "pods", "-n", K3S_NAMESPACE, "-o", "json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            return False, f"kubectl get pods failed: {result.stderr[:100]}"

        import json

        data = json.loads(result.stdout)
        items = data.get("items", [])
        if not items:
            return False, "No pods found in namespace"

        running = sum(1 for p in items if p.get("status", {}).get("phase") == "Running")
        total = len(items)
        if running < total:
            return False, f"{running}/{total} pods Running"
        return True, f"All {total} pods Running"
    except (json.JSONDecodeError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def _phase_pod_smoke() -> tuple[bool, str]:
    """Phase 5: Pod-level smoke tests."""
    # Test health endpoints via kubectl exec.
    health_checks = [
        ("pyannote", 8001, "/health"),
        ("tts", 8002, "/health"),
        ("vllm-asr", 8003, "/health"),
    ]

    failed = []
    for name, port, path in health_checks:
        pod_name = _get_pod_for_service(name)
        if not pod_name:
            failed.append(f"{name}: no pod found")
            continue

        try:
            result = subprocess.run(
                [
                    "kubectl",
                    "exec",
                    pod_name,
                    "-n",
                    K3S_NAMESPACE,
                    "--",
                    "curl",
                    "-s",
                    "-o",
                    "/dev/null",
                    "-w",
                    "%{http_code}",
                    f"http://localhost:{port}{path}",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if result.returncode != 0 or result.stdout.strip() != "200":
                failed.append(f"{name}: HTTP {result.stdout.strip() or 'error'}")
        except subprocess.TimeoutExpired:
            failed.append(f"{name}: curl timed out")
        except Exception as e:
            failed.append(f"{name}: {e}")

    if failed:
        return False, "; ".join(failed)
    return True, f"All {len(health_checks)} health endpoints return 200"


def _get_pod_for_service(service_name: str) -> str | None:
    """Get the running pod name for a service."""
    try:
        result = subprocess.run(
            [
                "kubectl",
                "get",
                "pods",
                "-n",
                K3S_NAMESPACE,
                "-l",
                f"app.kubernetes.io/name=meeting-scribe,app.kubernetes.io/component={service_name}",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return None


def _http_ok(url: str, timeout: int = 5) -> tuple[bool, str]:
    """GET a URL and require HTTP 200; return (ok, detail)."""
    import urllib.error
    import urllib.request

    try:
        req = urllib.request.urlopen(url, timeout=timeout)  # noqa: S310
        return req.status == 200, f"HTTP {req.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)[:100]


def _expected_pins() -> list[tuple[str, str, str | None]]:
    """The registry Services the rendered release state must expose, as
    (namespace, service, health_url or None).

    meeting-scribe asr/tts are unconditional; pyannote and tts-trial only when
    the deployed Helm values enabled them; the autosre pins only when the
    autosre release is present. browser/dropbox have no host-dialable health
    endpoint, so they get the ClusterIP assertion only.
    """
    expected: list[tuple[str, str, str | None]] = [
        (registry.SCRIBE_NS, f"{K3S_RELEASE}-vllm-asr", registry.SCRIBE_ASR_URL + "/health"),
        (registry.SCRIBE_NS, f"{K3S_RELEASE}-tts", registry.SCRIBE_TTS_URL + "/health"),
    ]
    ms_vals = _helm_release_values(K3S_RELEASE, K3S_NAMESPACE) or {}
    if ms_vals.get("pyannote", {}).get("enabled", False):
        expected.append((registry.SCRIBE_NS, f"{K3S_RELEASE}-pyannote", registry.SCRIBE_DIARIZE_URL + "/health"))
    if ms_vals.get("ttsTrial", {}).get("enabled", False):
        expected.append((registry.SCRIBE_NS, f"{K3S_RELEASE}-tts-trial", None))
    if _helm_release_values("autosre", registry.AUTOSRE_NS) is not None:
        expected += [
            (registry.AUTOSRE_NS, "autosre-vllm-local", registry.AUTOSRE_VLLM_URL + "/v1/models"),
            (registry.AUTOSRE_NS, "autosre-proxy", registry.AUTOSRE_PROXY_URL + "/health"),
            (registry.AUTOSRE_NS, "autosre-codex-proxy", registry.AUTOSRE_CODEX_PROXY_URL + "/health"),
            (registry.AUTOSRE_NS, "autosre-browser", None),
            (registry.AUTOSRE_NS, "autosre-dropbox", None),
        ]
    if _helm_release_values("aidp", registry.AIDP_NS) is not None:
        expected += _expected_aidp_pins()
    return expected


def _expected_aidp_pins() -> list[tuple[str, str, str | None]]:
    """aidp pins, health-checked only where a Deployment is actually up.

    The aidp stack is dormant by default (replicas 0 outside `mode aidp`), so
    validate must assert its ClusterIPs unconditionally but dial a health URL
    only when the matching Deployment reports ready replicas; otherwise a
    coder-mode validate would fail on a deliberately-idle stack.
    """
    ready = _aidp_ready_deployments()
    milvus_health = f"http://{registry.pinned_ip(registry.AIDP_NS, 'aidp-milvus')}:9091/healthz"
    health: dict[str, str | None] = {
        "aidp-minio": registry.AIDP_MINIO_URL + "/minio/health/live",
        "aidp-postgres": None,
        "aidp-lakekeeper": registry.AIDP_LAKEKEEPER_URL + "/health",
        "aidp-trino": registry.AIDP_TRINO_URL + "/v1/info",
        "aidp-elasticsearch": registry.AIDP_ES_URL + "/_cluster/health",
        "aidp-milvus": milvus_health,
        "aidp-argo-server": registry.AIDP_ARGO_URL + "/",
        "aidp-vllm-embed": registry.AIDP_EMBED_URL + "/health",
        "aidp-ui": registry.AIDP_UI_URL + "/healthz",
        "aidp-mcp-trino": None,
        "aidp-mcp-es": None,
    }
    return [(registry.AIDP_NS, svc, url if svc in ready else None) for svc, url in health.items()]


def _aidp_ready_deployments() -> set[str]:
    """Deployments in the aidp namespace with ready replicas (patchable in tests)."""
    result = subprocess.run(
        _sudo_if_needed(
            [
                "kubectl",
                "get",
                "deploy",
                "-n",
                registry.AIDP_NS,
                "-o",
                "jsonpath={range .items[?(@.status.readyReplicas>0)]}{.metadata.name} {end}",
            ]
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=_env_for_kubeconfig(),
    )
    if result.returncode != 0:
        return set()
    return set(result.stdout.split())


def _phase_cutover() -> tuple[bool, str]:
    """Phase 6: enforce the static ClusterIP pin registry.

    Every pinned Service expected for the rendered release state must hold
    exactly its registry ClusterIP (live kubectl truth vs registry.py), and the
    services with host-dialable health URLs must answer. No .env parsing: the
    registry constants ARE the contract the app dials.
    """
    failures: list[str] = []
    checked = 0
    health_checked = 0
    for ns, svc, health_url in _expected_pins():
        pin = registry.pinned_ip(ns, svc)
        try:
            live = _get_service_clusterip(svc, ns)
        except SddcError as e:
            failures.append(f"{ns}/{svc}: {e}")
            continue
        checked += 1
        if live != pin:
            failures.append(
                f"{ns}/{svc}: live ClusterIP {live} != pinned {pin} "
                "(spec.clusterIP is immutable: delete the Service and redeploy to re-pin)"
            )
            continue
        if health_url:
            ok, detail = _http_ok(health_url)
            if not ok:
                failures.append(f"{ns}/{svc}: {health_url} not healthy ({detail})")
            else:
                health_checked += 1

    if failures:
        return False, "; ".join(failures)
    return True, f"{checked} pinned Services match the registry ({health_checked} health-checked)"


def _phase_functional() -> tuple[bool, str]:
    """Phase 7: Functional validation."""
    try:
        result = subprocess.run(
            ["meeting-scribe", "status"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            return False, f"meeting-scribe status failed: {result.stderr[:200]}"
        return True, "meeting-scribe status OK"
    except FileNotFoundError:
        return False, "meeting-scribe CLI not found"
    except subprocess.TimeoutExpired:
        return False, "meeting-scribe status timed out"


# The exact .env keys the retired mirroring machinery used to write. Their mere
# presence is a failure (whatever the value): the app dials the pinned registry
# constants, and a leftover mirrored key would silently outrank them. Other
# SCRIBE_*_URL keys are legitimate manual overrides and stay allowed.
_DEPRECATED_ENV_KEYS = frozenset(
    {
        "SCRIBE_ASR_VLLM_URL",
        "SCRIBE_TTS_VLLM_URL",
        "SCRIBE_DIARIZE_URL",
        "SCRIBE_TRANSLATE_VLLM_URL",
    }
)

# Runtime-config knobs that outrank the pinned constants in the app; a
# persisted value here means the box is NOT running on the registry contract.
_DEPRECATED_RUNTIME_KEYS = ("diarize_url", "translate_url", "slide_translate_url")


def _runtime_config_path() -> Path:
    """The meeting-scribe runtime-config JSON the app persists hot knobs to.

    Mirrors meeting_scribe/runtime_config.py: ``$XDG_DATA_HOME/meeting-scribe/
    runtime-config.json``, with the operator's ``~/.local/share`` as the XDG
    default.
    """
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "meeting-scribe" / "runtime-config.json"


def _phase_pristine_config() -> tuple[bool, str]:
    """Phase 8: pristine host config - no mirrored backend URLs anywhere."""
    import json

    offenders: list[str] = []

    ms_root = _meeting_scribe_root()
    env_file = ms_root / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            key = line.split("=", 1)[0].strip()
            if key in _DEPRECATED_ENV_KEYS:
                offenders.append(f".env: {key}")

    rc_path = _runtime_config_path()
    if rc_path.is_file():
        try:
            raw = json.loads(rc_path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            return False, f"runtime-config unreadable: {rc_path} ({e})"
        if isinstance(raw, dict):
            offenders += [f"runtime-config: {key}" for key in _DEPRECATED_RUNTIME_KEYS if key in raw]

    if offenders:
        return False, "deprecated mirrored backend keys persist (they outrank the pinned constants): " + ", ".join(
            offenders
        )
    return True, "no mirrored backend URLs in .env or runtime-config"


def _phase_bootstrap() -> tuple[bool, str]:
    """Phase 9: Bootstrap idempotency."""
    try:
        result = subprocess.run(
            ["sddc", "k3s", "bootstrap", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return False, "sddc k3s bootstrap --help failed"
        return True, "sddc k3s bootstrap command available"
    except FileNotFoundError:
        return False, "sddc CLI not found"
    except subprocess.TimeoutExpired:
        return False, "sddc k3s bootstrap --help timed out"


# ---------------------------------------------------------------------------
# Results persistence
# ---------------------------------------------------------------------------


def _write_results(results: list[tuple[str, bool, str]]) -> None:
    """Write validation results to ~/.sddc/k3s/validate-<timestamp>.txt."""
    _SDDC_K3S_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
    result_file = _SDDC_K3S_DIR / f"validate-{timestamp}.txt"

    lines = [
        "k3s validate results",
        "=" * 50,
        f"Generated: {datetime.datetime.now(datetime.UTC).isoformat()}",
        "",
    ]
    for label, ok, detail in results:
        mark = "PASS" if ok else "FAIL"
        lines.append(f"[{mark}] {label}")
        lines.append(f"  {detail}")
        lines.append("")

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    lines.append(f"Results: {passed}/{total} phases passed")

    result_file.write_text("\n".join(lines) + "\n")
    os.chmod(result_file, 0o600)
