"""Shared helpers for the ``sddc aidp`` command group.

aidp is the k3s + helm data stack (MinIO / Postgres / Elasticsearch / Trino /
Lakekeeper / Argo Workflows / Milvus / an embedding vLLM / a web UI). It ships
DORMANT on the GB10 (activated by `sddc k3s mode aidp`, which time-shares the one
unified-memory GPU through the autosre latch) and runs as a PRODUCTION stack on
amd-gaming (x86_64, RTX 3080 Ti). This module owns the amd-gaming lifecycle
primitives: GPU pause/resume, the box-level GPU broker lease, the /run/aidp/active
marker, the UI token Secret, and the /etc/aidp/endpoints.env resolution file.

Every kubectl-touching helper is module-level so tests can monkeypatch it in
isolation (the pause/resume state machine in ``gpu.py`` is exercised that way).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from sddc.output import SddcError
from sddc.tools.gpu_broker import GpuBroker

AIDP_NAMESPACE = "aidp"

# The UI login token: on amd-gaming the token is minted + stored in this Secret
# (never rotated on redeploy); `sddc aidp token` reads it back. On the GB10 the
# aidp UI token is the appliance password instead (see k3s/deploy._deploy_aidp).
AIDP_UI_TOKEN_SECRET = "aidp-ui-token"  # noqa: S105 - k8s Secret resource name, not a credential
AIDP_UI_TOKEN_KEY = "token"  # noqa: S105 - Secret data key name

# GPU tenancy label. Deployments/CronWorkflows that claim the GPU carry
# aidp.sddc.info/gpu=true; the CPU services (MinIO, Postgres, ...) do not, so
# `up`/`down` and pause/resume can address the two tiers independently.
GPU_LABEL_KEY = "aidp.sddc.info/gpu"
GPU_LABEL_VALUE = "true"
GPU_LABEL = f"{GPU_LABEL_KEY}={GPU_LABEL_VALUE}"
# Records a GPU Deployment's replica count at pause time so resume restores it.
PRE_PAUSE_ANNOTATION = "aidp.sddc.info/pre-pause-replicas"

# Host state on tmpfs (/run is wiped each boot; the marker is re-set by resume).
_RUN_DIR = Path("/run/aidp")
MARKER = _RUN_DIR / "active"
LEASE_FILE = _RUN_DIR / "gpu.lease"

# Box-level GPU broker (shared with splatfarm). See broker_acquire().
BROKER_HOLDER = "aidp"

SPLAT_NAMESPACE = "splatfarm"

# resume VRAM gate (RTX 3080 Ti 12 GB): need this much free before we let the
# GPU tenants back up, or the embedding model OOMs on load.
VRAM_FLOOR_MIB = 9000


# ---------------------------------------------------------------------------
# subprocess primitives
# ---------------------------------------------------------------------------


def _kubectl(args: list[str], timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess:
    """Run a kubectl command with the operator kubeconfig + sudo-if-needed."""
    from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    return subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
        env=_env_for_kubeconfig(),
    )


def _sudo(*args: str, stdin: str | None = None, timeout: int = 60) -> tuple[int, str]:
    p = subprocess.run(["sudo", *args], input=stdin, capture_output=True, text=True, check=False, timeout=timeout)
    return p.returncode, (p.stdout + p.stderr).strip()


# ---------------------------------------------------------------------------
# Deployment tier helpers
# ---------------------------------------------------------------------------


def _deployment_items() -> list[dict]:
    r = _kubectl(["get", "deploy", "-n", AIDP_NAMESPACE, "-o", "json"])
    if r.returncode != 0:
        return []
    try:
        return json.loads(r.stdout).get("items", [])
    except ValueError, TypeError:
        return []


def all_deployment_names() -> list[str]:
    """Every aidp Deployment name (both tiers), sorted."""
    return sorted(it.get("metadata", {}).get("name", "") for it in _deployment_items() if it.get("metadata"))


def gpu_deployment_names() -> list[str]:
    """aidp Deployments labeled ``aidp.sddc.info/gpu=true`` (the GPU tier)."""
    r = _kubectl(
        [
            "get",
            "deploy",
            "-n",
            AIDP_NAMESPACE,
            "-l",
            GPU_LABEL,
            "--no-headers",
            "-o",
            "custom-columns=N:.metadata.name",
        ]
    )
    if r.returncode != 0:
        return []
    return sorted(n for n in r.stdout.split() if n)


def nongpu_deployment_names() -> list[str]:
    """aidp Deployments WITHOUT the GPU label (MinIO, Postgres, ES, Trino, ...)."""
    gpu = set(gpu_deployment_names())
    return [n for n in all_deployment_names() if n and n not in gpu]


def gpu_pod_names() -> list[str]:
    """Live pods carrying the GPU label (the pods pause must see drain to zero)."""
    r = _kubectl(
        ["get", "pods", "-n", AIDP_NAMESPACE, "-l", GPU_LABEL, "--no-headers", "-o", "custom-columns=N:.metadata.name"]
    )
    if r.returncode != 0:
        return []
    return [n for n in r.stdout.split() if n]


def deployment_spec_replicas(name: str) -> int:
    r = _kubectl(["get", "deploy", name, "-n", AIDP_NAMESPACE, "-o", "jsonpath={.spec.replicas}"])
    if r.returncode != 0:
        return 0
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


def deployment_ready_replicas(name: str) -> int:
    r = _kubectl(["get", "deploy", name, "-n", AIDP_NAMESPACE, "-o", "jsonpath={.status.readyReplicas}"])
    if r.returncode != 0:
        return 0
    try:
        return int(r.stdout.strip() or 0)
    except ValueError:
        return 0


def scale_deployment(name: str, replicas: int) -> tuple[bool, str]:
    r = _kubectl(["scale", "deploy", name, "-n", AIDP_NAMESPACE, f"--replicas={replicas}"])
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:200]


def annotate_pre_pause_replicas(name: str, replicas: int) -> bool:
    r = _kubectl(
        ["annotate", "deploy", name, "-n", AIDP_NAMESPACE, f"{PRE_PAUSE_ANNOTATION}={replicas}", "--overwrite"]
    )
    return r.returncode == 0


def read_pre_pause_replicas(name: str) -> int | None:
    """The recorded pre-pause replica count, or None if the annotation is absent."""
    for it in _deployment_items():
        if it.get("metadata", {}).get("name") != name:
            continue
        ann = it.get("metadata", {}).get("annotations") or {}
        val = ann.get(PRE_PAUSE_ANNOTATION)
        if val is None:
            return None
        try:
            return int(val)
        except ValueError, TypeError:
            return None
    return None


# ---------------------------------------------------------------------------
# CronWorkflow + Workflow helpers (Argo)
# ---------------------------------------------------------------------------


def gpu_cronworkflow_names() -> list[str]:
    r = _kubectl(
        [
            "get",
            "cronworkflow",
            "-n",
            AIDP_NAMESPACE,
            "-l",
            GPU_LABEL,
            "--no-headers",
            "-o",
            "custom-columns=N:.metadata.name",
        ]
    )
    if r.returncode != 0:
        return []
    return sorted(n for n in r.stdout.split() if n)


def set_cronworkflow_suspend(name: str, suspend: bool) -> tuple[bool, str]:
    r = _kubectl(
        [
            "patch",
            "cronworkflow",
            name,
            "-n",
            AIDP_NAMESPACE,
            "--type=merge",
            "-p",
            json.dumps({"spec": {"suspend": suspend}}),
        ]
    )
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:200]


def running_gpu_workflow_names() -> list[str]:
    """Names of Running/Pending Workflows spawned by a GPU CronWorkflow.

    Argo stamps child workflows with ``workflows.argoproj.io/cron-workflow=<name>``,
    so we select on that for each suspended GPU CronWorkflow rather than guessing.
    """
    names: list[str] = []
    for cron in gpu_cronworkflow_names():
        r = _kubectl(
            [
                "get",
                "workflow",
                "-n",
                AIDP_NAMESPACE,
                "-l",
                f"workflows.argoproj.io/cron-workflow={cron}",
                "-o",
                "json",
            ]
        )
        if r.returncode != 0:
            continue
        try:
            items = json.loads(r.stdout).get("items", [])
        except ValueError, TypeError:
            continue
        for wf in items:
            phase = wf.get("status", {}).get("phase", "")
            if phase in ("Running", "Pending", ""):
                name = wf.get("metadata", {}).get("name")
                if name:
                    names.append(name)
    return names


def stop_workflow(name: str) -> tuple[bool, str]:
    """Stop a Running Workflow (argo CLI if present, else patch spec.shutdown=Stop)."""
    import shutil

    if shutil.which("argo"):
        from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed

        r = subprocess.run(
            _sudo_if_needed(["argo", "stop", name, "-n", AIDP_NAMESPACE]),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=_env_for_kubeconfig(),
        )
        if r.returncode == 0:
            return True, "argo stop"
    r = _kubectl(
        [
            "patch",
            "workflow",
            name,
            "-n",
            AIDP_NAMESPACE,
            "--type=merge",
            "-p",
            json.dumps({"spec": {"shutdown": "Stop"}}),
        ]
    )
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:200]


# ---------------------------------------------------------------------------
# GPU + marker state
# ---------------------------------------------------------------------------


def marker_present() -> bool:
    """True when /run/aidp/active exists (the GPU tenants are resumed)."""
    return MARKER.exists()


def set_marker() -> tuple[bool, str]:
    # _sudo returns (returncode, output); callers of these two want a real
    # boolean, and rc 0 == success would otherwise read as falsy.
    rc, out = _sudo("install", "-D", "-m", "0644", "/dev/null", str(MARKER))
    return rc == 0, out


def clear_marker() -> tuple[bool, str]:
    rc, out = _sudo("rm", "-f", str(MARKER))
    return rc == 0, out


def gpu_compute_pids() -> list[str]:
    """PIDs holding a GPU compute context (empty = GPU idle)."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return []
    if r.returncode != 0:
        return []
    return [p.strip() for p in r.stdout.strip().splitlines() if p.strip()]


def vram_free_mib() -> int | None:
    """Free VRAM in MiB from nvidia-smi, or None if unreadable."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return None
    if r.returncode != 0:
        return None
    lines = [ln for ln in r.stdout.strip().splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        return int(lines[0].split()[0])
    except ValueError, IndexError:
        return None


# A real splat train/render claims GiB of VRAM; tiny helpers (persistence
# daemons, the broker itself) sit far below this and must not block aidp.
_OTHER_COMPUTE_MIB = 512


def splat_trainer_running() -> bool:
    """True if someone else's real GPU compute is on the card right now.

    Splat trainers on amd-gaming are HOST processes (venvs on /scratch driven
    by the box GPU broker), not k8s pods; the splatfarm namespace pod is the
    always-on coordinator and never holds the GPU. So the trainer signal is
    actual compute usage on the card, and the broker lease taken right after
    this check is the atomic authority that closes the remaining race.
    """
    r = subprocess.run(
        ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        return False
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) >= _OTHER_COMPUTE_MIB:
            return True
    return False


# ---------------------------------------------------------------------------
# GPU broker lease (box-level authority shared with splatfarm)
# ---------------------------------------------------------------------------


# The box-wide GPU mutex on amd-gaming is the flock on /run/lock/amd-gpu.lock:
# the gpu-broker (ollama vision proxy) holds it while inference is resident and
# splathaus takes it via gpu-lock-run before COLMAP/gsplat. gpu_broker.py is a
# FastAPI server with no acquire/release CLI, so aidp joins the SAME flock
# instead: a transient systemd unit runs gpu-lock-run holding the lock for as
# long as the aidp GPU tier is up (an flock dies with its holder process, so a
# unit, not a CLI call, must own it). Stop the unit and the lock releases.
GPU_LOCK_RUN = "/usr/local/bin/gpu-lock-run"
GPU_LOCK_FILE = "/run/lock/amd-gpu.lock"
LEASE_UNIT = "sddc-aidp-gpu-lease"


# The holder-aware flock/transient-unit machinery lives in tools.gpu_broker now,
# shared with meeting-scribe so the two hold the SAME lock file (mutual
# exclusion) under different unit names. aidp does NOT drain-fence on acquire:
# its resume path already VRAM-gates and rolls back, and the fence is scribe's.
_BROKER = GpuBroker(
    lock_file=GPU_LOCK_FILE,
    lease_unit=LEASE_UNIT,
    holder=BROKER_HOLDER,
    gpu_lock_run=GPU_LOCK_RUN,
    lease_file=LEASE_FILE,
    sudo=_sudo,
)


def broker_acquire(holder: str = BROKER_HOLDER) -> tuple[bool, str]:
    """Acquire the box GPU lease. Returns (ok, holder-description)."""
    return _BROKER.acquire()


def broker_release(holder: str = BROKER_HOLDER) -> None:
    _BROKER.release()


def broker_holder() -> str | None:
    return _BROKER.current_holder()


# ---------------------------------------------------------------------------
# UI token Secret
# ---------------------------------------------------------------------------


def read_ui_token() -> str | None:
    """The aidp-ui-token Secret value, or None when the Secret is absent."""
    import base64

    r = _kubectl(
        ["get", "secret", AIDP_UI_TOKEN_SECRET, "-n", AIDP_NAMESPACE, "-o", f"jsonpath={{.data.{AIDP_UI_TOKEN_KEY}}}"]
    )
    if r.returncode != 0 or not r.stdout.strip():
        return None
    try:
        return base64.b64decode(r.stdout.strip()).decode()
    except ValueError, UnicodeDecodeError:
        return None


def ensure_ui_token() -> str:
    """Return the aidp UI token value: the live Secret's if one exists, else a fresh mint.

    Unlike splatfarm's viewer secret, the aidp chart RENDERS and owns the
    aidp-ui-token Secret from --set ui.token, so this function must never
    kubectl-create the object (helm refuses to adopt a CLI-created Secret:
    invalid ownership metadata). Reusing the live value keeps the token
    stable across redeploys; helm rewrites the same bytes and nothing rotates.
    """
    import secrets

    existing = read_ui_token()
    if existing:
        return existing
    return secrets.token_urlsafe(24)


# ---------------------------------------------------------------------------
# /etc/aidp/endpoints.env (host aidp CLI resolution off the GB10)
# ---------------------------------------------------------------------------

ENDPOINTS_PATH = Path("/etc/aidp/endpoints.env")

# The host-facing endpoints the aidp CLI resolves. Each entry is
# (service, exact env key Settings.load() reads, value template). The keys
# MUST match aidp's config.py contract verbatim: anything else is silently
# ignored there and the CLI falls back to the GB10 10.96 defaults, which
# blackhole on a 10.43-band box (that failure mode looked like a total
# smoke-suite hang, not a config error). Generation is deliberately absent:
# on profiles where it is external the chart env is the source of truth.
_ENDPOINT_SERVICES: list[tuple[str, str, str]] = [
    ("aidp-minio", "AIDP_MINIO_URL", "http://{ip}:{port}"),
    ("aidp-postgres", "AIDP_POSTGRES_URL", "{ip}:{port}"),
    ("aidp-lakekeeper", "AIDP_LAKEKEEPER_URL", "http://{ip}:{port}"),
    ("aidp-trino", "AIDP_TRINO_URL", "http://{ip}:{port}"),
    ("aidp-elasticsearch", "AIDP_ELASTICSEARCH_URL", "http://{ip}:{port}"),
    ("aidp-milvus", "AIDP_MILVUS_URL", "{ip}:{port}"),
    ("aidp-argo-server", "AIDP_ARGO_URL", "http://{ip}:{port}"),
    ("aidp-vllm-embed", "AIDP_EMBED_VLLM_URL", "http://{ip}:{port}"),
    ("aidp-visual-embed", "AIDP_VISUAL_EMBED_URL", "http://{ip}:{port}"),
    ("aidp-mcp-trino", "AIDP_MCP_TRINO_URL", "http://{ip}:{port}/mcp"),
    ("aidp-mcp-es", "AIDP_MCP_ES_URL", "http://{ip}:{port}/mcp"),
    ("aidp-ui", "AIDP_UI_URL", "https://{ip}:{port}"),
]


def endpoints_env_text(base: str) -> str:
    """The /etc/aidp/endpoints.env body for a service-CIDR /24 ``base``."""
    from sddc.commands.k3s import registry

    pins = registry.aidp_pins_for_base(base)
    lines = [
        "# AIDP host-facing endpoints. Generated by `sddc k3s deploy --stack aidp`.",
        "# Do not edit by hand: re-run the deploy to regenerate.",
        f"AIDP_PIN_BASE={base}",
    ]
    for svc, key, template in _ENDPOINT_SERVICES:
        ip, port = pins[svc]
        lines.append(f"{key}={template.format(ip=ip, port=port)}")
    # The Mac generation front's CA rides the appliance-certs dir; the host
    # CLI verifies against it only when the PEM has actually been delivered.
    generation_ca = Path("/data/aidp/certs/generation-ca.pem")
    if generation_ca.exists():
        lines.append(f"AIDP_GENERATION_CA={generation_ca}")
    lines.extend(_generation_endpoint_lines())
    return "\n".join(lines) + "\n"


def _generation_endpoint_lines() -> list[str]:
    """Host-facing generation URL + model, mirrored from the live chart env.

    Profiles with an EXTERNAL generation endpoint carry it only in the pod
    ConfigMap; without these lines the host CLI falls back to the GB10
    autosre default, which blackholes off-box. The bearer key is deliberately
    NOT written here (endpoints.env is 0644): the smoke reads it from the
    aidp-generation-key Secret at run time.
    """
    r = _kubectl(
        [
            "get",
            "configmap",
            "aidp-env",
            "-n",
            AIDP_NAMESPACE,
            "-o",
            "jsonpath={.data.AIDP_GENERATION_VLLM_URL} {.data.AIDP_GENERATION_MODEL}",
        ]
    )
    if r.returncode != 0 or not r.stdout.strip():
        return []
    parts = r.stdout.strip().split(None, 1)
    url = parts[0]
    if "autosre" in url:
        return []
    lines = [f"AIDP_GENERATION_VLLM_URL={url}"]
    if len(parts) > 1 and parts[1].strip():
        lines.append(f"AIDP_GENERATION_MODEL={parts[1].strip()}")
    return lines


def write_endpoints_env(base: str) -> Path:
    """Write /etc/aidp/endpoints.env (sudo install) so the host aidp CLI resolves."""
    import tempfile

    text = endpoints_env_text(base)
    fd, tmp = tempfile.mkstemp(prefix="aidp-endpoints-", suffix=".env")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    try:
        rc, out = _sudo("install", "-D", "-m", "0644", tmp, str(ENDPOINTS_PATH))
    finally:
        Path(tmp).unlink(missing_ok=True)
    if rc != 0:
        raise SddcError(f"could not write {ENDPOINTS_PATH}: {out[:200]}")
    return ENDPOINTS_PATH
