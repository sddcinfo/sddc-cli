"""sddc k3s mode - GPU-exclusive mode switching on the GB10 (unified-memory box).

The GB10 (DGX Spark) has 121 GB of UNIFIED memory (CPU + GPU share one LPDDR5X
pool), and k8s resource limits do NOT bound GPU memory. A single vLLM model alone
holds ~81 GB, so the heavy GPU consumers cannot all co-reside. The cluster
time-shares the GPU between a small set of named modes:

    sddc k3s mode                 # show modes + which is active
    sddc k3s mode coder           # shared: coding vLLM + meeting-scribe together
    sddc k3s mode dedicated       # full GPU + 256k context for coding, scribe off
    sddc k3s mode imagegen        # SwarmUI/ComfyUI owns the GPU
    sddc k3s mode splat           # OpenSplat training + field Wi-Fi owns the GPU
    sddc k3s mode --json          # the mode model (for the :4443 admin console)

The coding-stack switches (coder / dedicated / imagegen) delegate to the durable,
failure-atomic autosre dedicated machinery. `coder` is the shared baseline with
meeting-scribe running alongside the coding vLLM (priority scheduling lets
translation preempt coding); `dedicated` bounces the vLLM onto the coding overlay
(higher gpu-util, 256k context, preemption off) and starts the autoswe
orchestrator; `splat` scales the GPU tenants to 0 itself, drains the GPU, then
brings up splatfarm and hands the radio to the field AP. `sddc k3s gpu-boot`
installs a boot unit that asserts `coder` after k3s, so the appliance default is
meeting-scribe and dedicated/imagegen/splat are ephemeral manual opt-ins.

DETECTION reads CLUSTER reality, not the per-user autosre latch (XDG state, which
only the user who switched can see): scribe/imagegen/splatfarm replicas plus the
live vLLM gpu-util, so the CLI and the :4443 console (different users) always
agree. The mode set is declared once in `_MODES`; the admin console renders from
`mode --json`, so adding a mode here surfaces it in the UI with no further code.

Runs ON the GB10 (needs the k3s kubeconfig + nvidia-smi locally), same as
`sddc k3s svc`. Unified-memory note: `nvidia-smi --query-gpu=memory.free` reports
`[N/A]` on the GB10, so the drain check uses the compute-process list (empty = GPU
idle) and /proc/meminfo `MemAvailable` as the free-memory proxy.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from sddc.commands.k3s._core import _env_for_kubeconfig, _sudo_if_needed
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@dataclass(frozen=True)
class GpuMode:
    """A selectable GPU mode. Pure display metadata; behavior is in `_activate`."""

    name: str
    label: str
    description: str


# The canonical mode set. Order is the UI order. Keep behavior in `_activate`.
_MODES: tuple[GpuMode, ...] = (
    GpuMode(
        "coder",
        "Coder (shared)",
        "Coding model and meeting transcription share the GPU. The normal appliance mode.",
    ),
    GpuMode(
        "dedicated",
        "Dedicated coding",
        "Full GPU and the 256k context go to the coding model; meeting transcription is paused.",
    ),
    GpuMode(
        "imagegen",
        "Image generation",
        "The GPU runs image generation (SwarmUI); meeting transcription is paused.",
    ),
    GpuMode(
        "splat",
        "Splat 3D",
        "The GPU runs OpenSplat training and the field Wi-Fi; meeting transcription is paused.",
    ),
    GpuMode(
        "aidp",
        "AI Data Platform",
        "The GPU runs the AI Data Platform demo stack beside a smaller coding model; meeting transcription is paused.",
    ),
)
_MODE_BY_NAME = {m.name: m for m in _MODES}
# Back-compat aliases: the old mutually-exclusive command had `coding` and
# `scribe`; both now mean the shared `coder` mode (so `coding` never kills scribe).
_ALIASES = {"coding": "coder", "scribe": "coder"}
_CHOICES = sorted({*_MODE_BY_NAME, *_ALIASES})

# Helm release -> namespace for detection and scaling.
_AUTOSRE = ("autosre", "autosre")
_SCRIBE = ("meeting-scribe", "meeting-scribe")
_IMAGEGEN = ("imagegen", "imagegen")
_SPLAT = ("splatfarm", "splatfarm")
_AIDP = ("aidp", "aidp")
# aidp Deployments that claim GPU/unified memory: scaled up LAST, behind the
# free-memory gate (the CPU services come up first and are cheap).
_AIDP_GPU_DEPLOYS = frozenset({"aidp-milvus", "aidp-vllm-embed"})

# Cross-user source of truth for shared|dedicated (written by autosre up/down):
# (name, namespace). Read instead of the per-user latch so every user agrees.
_GPU_PROFILE_CM = ("meeting-scribe-gpu-profile", "kube-system")

_MEMINFO = Path("/proc/meminfo")


# --- kubectl + GPU helpers --------------------------------------------------


def _kubectl(*args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _sudo_if_needed(["kubectl", *args]),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=_env_for_kubeconfig(),
    )


def _deployments_for(release: str, namespace: str) -> list[str]:
    """Names of the deployments belonging to a Helm release (empty if absent)."""
    r = _kubectl(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "--no-headers",
        "-o",
        "custom-columns=NAME:.metadata.name",
    )
    if r.returncode != 0:
        return []
    return [d for d in r.stdout.strip().splitlines() if d]


def _replicas_column(release: str, namespace: str, column: str) -> int:
    """Sum a numeric deployment column (e.g. status.readyReplicas) for a release."""
    r = _kubectl(
        "get",
        "deployments",
        "-n",
        namespace,
        "-l",
        f"app.kubernetes.io/instance={release}",
        "--no-headers",
        "-o",
        f"custom-columns=N:{column}",
    )
    if r.returncode != 0:
        return 0
    total = 0
    for line in r.stdout.strip().splitlines():
        line = line.strip()
        if line.isdigit():
            total += int(line)
    return total


def _running_replicas(release: str, namespace: str) -> int:
    """Total ready replicas across a release's deployments (0 = stopped/absent)."""
    return _replicas_column(release, namespace, ".status.readyReplicas")


def _spec_replicas(release: str, namespace: str) -> int:
    """Total DESIRED replicas (spec) across a release's deployments."""
    return _replicas_column(release, namespace, ".spec.replicas")


def _scale(namespace: str, deployment: str, replicas: int) -> tuple[bool, str]:
    r = _kubectl("scale", "deployment", deployment, "-n", namespace, f"--replicas={replicas}")
    return r.returncode == 0, (r.stderr or r.stdout).strip()[:120]


def _gpu_compute_pids() -> list[str]:
    """PIDs holding a GPU compute context (empty = GPU idle). The drain signal."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return []
    if r.returncode != 0:
        return []
    return [p.strip() for p in r.stdout.strip().splitlines() if p.strip()]


def _mem_available_gb() -> float | None:
    """MemAvailable in GiB (unified-pool free-memory proxy), or None off-box."""
    try:
        text = _MEMINFO.read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / (1024 * 1024)
    return None


def _wait_for_drain(wait_seconds: int) -> None:
    """Poll until no GPU compute procs remain, up to wait_seconds."""
    deadline = time.monotonic() + wait_seconds
    while True:
        pids = _gpu_compute_pids()
        if not pids:
            return
        if time.monotonic() >= deadline:
            click.secho(
                f"  GPU still has {len(pids)} compute proc(s) after {wait_seconds}s "
                f"(pids {','.join(pids)}); proceeding anyway.",
                fg="yellow",
            )
            return
        click.echo(f"  waiting for GPU to drain ({len(pids)} proc(s) left)...")
        time.sleep(5)


# --- autosre latch + sub-command shells -------------------------------------


def _autosre_bin() -> str:
    return shutil.which("autosre") or str(Path.home() / ".local" / "bin" / "autosre")


def _sddc_bin() -> str:
    return shutil.which("sddc") or str(Path.home() / ".local" / "bin" / "sddc")


def _run(argv: list[str], timeout: int = 1800) -> tuple[int, str]:
    p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, (p.stdout + p.stderr).strip()


def _autosre_dedicated(*args: str, timeout: int = 1800) -> tuple[int, str]:
    return _run([_autosre_bin(), "dedicated", *args], timeout=timeout)


def _latch(strict: bool) -> tuple[str, str]:
    """Parse the autosre GPU latch as (mode, phase).

    strict=True (mutations) raises if the latch cannot be read, so a switch never
    proceeds on a wrong assumption. strict=False (display) defaults to shared/done.
    """
    rc, out = _autosre_dedicated("status", timeout=30)
    if rc != 0:
        if strict:
            raise SddcError(
                "could not read the autosre GPU latch (`autosre dedicated status` failed); "
                "resolve that before switching modes."
            )
        return "shared", "done"
    mode, phase = "", ""
    for line in out.splitlines():
        if line.startswith("mode:"):
            mode = line.split(":", 1)[1].strip()
        elif line.startswith("phase:"):
            phase = line.split(":", 1)[1].strip()
    if not mode:
        if strict:
            raise SddcError("could not parse the autosre GPU latch; resolve it before switching.")
        return "shared", "done"
    return mode, phase or "done"


def _normalize_to_shared() -> None:
    """Bring the latch to the `shared` baseline, safely, before another switch.

    Leaving imagegen goes through `sddc imagegen down` (it scales SwarmUI to 0 and
    waits for the pod to be deleted BEFORE vLLM restarts, so the two never co-hold
    the unified pool). Leaving dedicated runs `autosre dedicated down` (stops the
    autoswe orchestrator, restores the shared vLLM profile + scribe from snapshot).
    """
    mode, phase = _latch(strict=True)
    if mode == "imagegen" or phase.startswith("ig-up:"):
        rc, out = _run([_sddc_bin(), "imagegen", "down"])
        if rc != 0:
            raise SddcError(f"leaving imagegen (`sddc imagegen down`) failed: {out[:300]}")
    elif mode == "aidp" or phase.startswith("aidp-up:"):
        # `dedicated down` parks the aidp namespace (GPU pods deleted) BEFORE
        # restoring the 0.60 vLLM, so the pool is never co-held mid-switch.
        rc, out = _autosre_dedicated("down", "--yes")
        if rc != 0:
            raise SddcError(f"`autosre dedicated down` (from aidp) failed: {out[:300]}")
    elif mode == "dedicated" or phase.startswith(("up:", "down:")):
        rc, out = _autosre_dedicated("down", "--yes")
        if rc != 0:
            raise SddcError(f"`autosre dedicated down` failed: {out[:300]}")


# --- mode activation --------------------------------------------------------


def _activate_coder() -> None:
    _normalize_to_shared()
    # Recover the vLLM if a prior `splat` scaled it to 0 (the latch read shared, so
    # the normalize was a no-op). No-op when it is already at 1.
    for dep in _deployments_for(*_AUTOSRE):
        ok, err = _scale(_AUTOSRE[1], dep, 1)
        click.echo(f"  vllm {dep} -> 1: {'OK' if ok else 'FAIL ' + err}")
    # Bring meeting-scribe back ONLY when it was left fully scaled to 0 (the
    # snapshot restore in `down` already handles the normal cycle and keeps the
    # chart's on-demand defaults, e.g. TTS at 0). Re-applying the chart is the
    # meeting-scribe-owned way to restore its replica intent; best effort.
    if _deployments_for(*_SCRIBE) and _spec_replicas(*_SCRIBE) == 0:
        click.echo("  meeting-scribe is fully scaled down; restoring its baseline ...")
        rc, out = _run([_sddc_bin(), "k3s", "deploy", "--stack", "meeting-scribe"])
        if rc != 0:
            click.secho(f"  meeting-scribe restore failed (coding still works): {out[:200]}", fg="yellow")


def _activate_dedicated() -> None:
    _normalize_to_shared()
    rc, out = _autosre_dedicated("up", "--yes")
    if rc != 0:
        raise SddcError(f"`autosre dedicated up` failed: {out[:300]}")


def _activate_imagegen() -> None:
    # `sddc imagegen up` is the reconciler: it normalizes out of dedicated, vacates
    # the GPU via the latch, AND deploys + readiness-checks SwarmUI.
    rc, out = _run([_sddc_bin(), "imagegen", "up"])
    if rc != 0:
        raise SddcError(f"`sddc imagegen up` failed: {out[:300]}")


def _activate_splat(min_free_gb: float, wait_seconds: int) -> None:
    # splat is outside the latch, so normalize first (stops the autoswe orchestrator
    # if dedicated; drains SwarmUI if imagegen), then scale the latch tenants to 0
    # and drain the GPU before starting the heavy splat workload.
    _normalize_to_shared()
    for release, namespace in (_AUTOSRE, _SCRIBE, _IMAGEGEN, _AIDP):
        for dep in _deployments_for(release, namespace):
            ok, err = _scale(namespace, dep, 0)
            click.echo(f"  stop {dep} -> 0: {'OK' if ok else 'FAIL ' + err}")
    _wait_for_drain(wait_seconds)
    mem = _mem_available_gb()
    if mem is not None and mem < min_free_gb:
        raise SddcError(
            f"only {mem:.1f} GiB available after draining (need >= {min_free_gb:.0f} GiB); "
            "not starting splat to avoid an OOM. Investigate, then retry."
        )
    for dep in _deployments_for(*_SPLAT):
        ok, err = _scale(_SPLAT[1], dep, 1)
        click.echo(f"  start splatfarm/{dep} -> 1: {'OK' if ok else 'FAIL ' + err}")
    _network_handoff("splat")


def _activate_aidp(min_free_gb: float) -> None:
    _normalize_to_shared()
    # The latch side (scribe pause + vLLM reprofile to 0.40/64k + activation
    # marker) is failure-atomic in autosre; only after it commits do we scale
    # the data stack up. The vLLM reload takes minutes; the default _run
    # timeout covers it.
    rc, out = _autosre_dedicated("aidp-up", "--yes")
    if rc != 0:
        raise SddcError(f"`autosre dedicated aidp-up` failed: {out[:300]}")
    deps = _deployments_for(*_AIDP)
    if not deps:
        raise SddcError(
            "no aidp Deployments found; run `sddc k3s deploy --stack aidp` first "
            "(the switch back is `sddc k3s mode coder`)."
        )
    for dep in sorted(d for d in deps if d not in _AIDP_GPU_DEPLOYS):
        ok, err = _scale(_AIDP[1], dep, 1)
        click.echo(f"  start {dep} -> 1: {'OK' if ok else 'FAIL ' + err}")
    # Gate the GPU claimants on real headroom: k8s does not account unified
    # memory, so this check is the only thing between us and an OOMed pool.
    mem = _mem_available_gb()
    if mem is not None and mem < min_free_gb:
        raise SddcError(
            f"only {mem:.1f} GiB available before the aidp GPU pods (need >= "
            f"{min_free_gb:.0f} GiB); not starting Milvus/embeddings to avoid an OOM."
        )
    for dep in sorted(d for d in deps if d in _AIDP_GPU_DEPLOYS):
        ok, err = _scale(_AIDP[1], dep, 1)
        click.echo(f"  start {dep} -> 1 (GPU): {'OK' if ok else 'FAIL ' + err}")


def _park_splat() -> None:
    """Scale splatfarm to 0 when activating any non-splat mode.

    splat lives outside the autosre latch, so nothing else stops it: after a
    reboot restored splat pods from etcd (boot unit failed, 2026-07-08), every
    later mode switch left them running and detection kept reporting splat.
    Parking it here makes leaving splat an invariant of activation itself.
    """
    for dep in _deployments_for(*_SPLAT):
        ok, err = _scale(_SPLAT[1], dep, 0)
        click.echo(f"  park splatfarm/{dep} -> 0: {'OK' if ok else 'FAIL ' + err}")


def _activate(target: str, min_free_gb: float, wait_seconds: int) -> None:
    if target != "splat":
        _park_splat()
    if target == "coder":
        _activate_coder()
    elif target == "dedicated":
        _activate_dedicated()
    elif target == "imagegen":
        _activate_imagegen()
    elif target == "splat":
        _activate_splat(min_free_gb, wait_seconds)
    elif target == "aidp":
        _activate_aidp(min_free_gb)
    else:  # pragma: no cover - guarded by click.Choice
        raise SddcError(f"unknown mode '{target}'")
    # Hand the radio back to the meeting-scribe AP for every non-splat mode.
    if target != "splat":
        _network_handoff(target)
    _report_coherence(target)


def _report_coherence(target: str) -> None:
    """Judge the box against the port-ownership contract after a switch and warn
    loudly if the end-state is incoherent.

    ``_network_handoff`` is best-effort with no rollback, so a step that failed
    (e.g. a meeting-scribe unit that did not stop) would otherwise leave a silent
    half-state - exactly the class of bug that makes a switch look fine while
    :80 / :443 are wrong. Informational only; never raises, never blocks a switch.
    """
    try:
        from sddc.commands import gb10_coherence as coh

        verdict = coh.evaluate(coh.gather())
    except Exception:  # pragma: no cover - defensive, must never break a switch
        return
    if verdict["coherent"]:
        click.secho(f"  coherence: OK ({verdict['mode']} mode)", fg="green")
        return
    click.secho("  coherence: INCOHERENT after switch (run `sddc gb10 doctor`):", fg="red")
    for issue in verdict["issues"]:
        click.secho(f"    - {issue.detail}", fg="red")
        click.echo(f"      fix: {issue.fix}")


def _network_handoff(name: str) -> None:
    """Flip the autonomous splat network with the GPU mode (GB10 only; no-op elsewhere).

    splat -> bring up the dedicated splatfarm-field AP (yields the single radio from
    the scribe AP) + start the host mDNS advertiser. Any other mode -> hand the
    radio back to the scribe AP + stop mDNS. Lazy imports keep this free of import
    cycles and tolerant of a partial install.
    """
    try:
        from sddc.commands.splatfarm.ap import (
            activate_field_ap,
            ap_managed_here,
            restore_scribe_ap,
        )
        from sddc.commands.splatfarm.captive import start_captive, stop_captive
        from sddc.commands.splatfarm.mdns import start_advertiser, stop_advertiser
    except Exception as e:  # pragma: no cover - defensive
        click.secho(f"  (network handoff unavailable: {e})", fg="yellow")
        return

    if not ap_managed_here():
        return  # not the GB10 - no splat/scribe APs to manage

    if name == "splat":
        cok, cmsg = start_captive()
        click.secho(f"  captive: {cmsg}", fg="green" if cok else "yellow")
        ok, msg = activate_field_ap("5g")
        click.secho(f"  net: {msg}", fg="green" if ok else "yellow")
        mok, mmsg = start_advertiser()
        click.secho(f"  mdns: {mmsg}", fg="green" if mok else "yellow")
    elif name == "aidp":
        # aidp's console pod takes :443 (hostPort, scribe TLS certs), so the
        # scribe WEB tier stays down while the net daemon + scribe AP return
        # (WiFi clients still reach the console). One primary UI per mode.
        sok, smsg = stop_advertiser()
        click.secho(f"  mdns: {smsg}", fg="green" if sok else "yellow")
        cok, cmsg = stop_captive(restore_web=False)
        click.secho(f"  captive: {cmsg}", fg="green" if cok else "yellow")
        ok, msg = restore_scribe_ap()
        click.secho(f"  net: {msg}", fg="green" if ok else "yellow")
    else:
        sok, smsg = stop_advertiser()
        click.secho(f"  mdns: {smsg}", fg="green" if sok else "yellow")
        cok, cmsg = stop_captive()
        click.secho(f"  captive: {cmsg}", fg="green" if cok else "yellow")
        ok, msg = restore_scribe_ap()
        click.secho(f"  net: {msg}", fg="green" if ok else "yellow")


# --- introspection (status + JSON model) ------------------------------------


_RELEASES = (_AUTOSRE, _SCRIBE, _IMAGEGEN, _SPLAT, _AIDP)
_DEDICATED_UTIL_FLOOR = 0.70  # shared profile is 0.60, dedicated is 0.78


def _gpu_profile() -> str:
    """The GPU profile (shared|dedicated) from the shared ConfigMap (fallback only).

    Used only when the live vLLM util is unreadable. The ConfigMap can lag reality
    (a meeting can bring scribe back up without rewriting it), so the util and the
    scribe-running signal are preferred. Returns "" if absent/unreadable.
    """
    r = _kubectl(
        "get",
        "configmap",
        _GPU_PROFILE_CM[0],
        "-n",
        _GPU_PROFILE_CM[1],
        "-o",
        "jsonpath={.data.profile}",
    )
    return r.stdout.strip() if r.returncode == 0 else ""


def _parse_vllm_util(deploy: dict[str, Any]) -> float | None:
    """The coding vLLM's gpu-memory-utilization from its container command/args."""
    try:
        containers = deploy["spec"]["template"]["spec"]["containers"]
    except KeyError, TypeError:
        return None
    for c in containers:
        joined = " ".join((c.get("command") or []) + (c.get("args") or []))
        m = re.search(r"gpu[-_]memory[-_]utilization[= ]+([0-9.]+)", joined)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                return None
    return None


def _deploy_snapshot() -> dict[str, Any]:
    """One kubectl call: per-release {spec, ready, count} + the live vLLM util.

    Reading everything from a single `kubectl get deploy -A` keeps `mode --json`
    (polled by the :4443 console) fast and robust: ~1 call instead of ~10, so a
    busy cluster does not make the GPU card time out and blank. A failed read
    returns the all-zeros snapshot: fine for DISPLAY, but a mutation must never
    interpret it as "nothing deployed" (use _deploy_snapshot_strict there).
    """
    snap: dict[str, Any] = {rel: {"spec": 0, "ready": 0, "count": 0} for rel, _ in _RELEASES}
    snap["vllm_util"] = None
    r = _kubectl("get", "deploy", "-A", "-o", "json", timeout=30)
    if r.returncode != 0:
        return snap
    try:
        items = json.loads(r.stdout).get("items", [])
    except ValueError, TypeError:
        return snap
    for it in items:
        meta = it.get("metadata", {})
        inst = meta.get("labels", {}).get("app.kubernetes.io/instance")
        rec = snap.get(inst) if isinstance(inst, str) else None
        if isinstance(rec, dict):
            rec["spec"] += int(it.get("spec", {}).get("replicas") or 0)
            rec["ready"] += int(it.get("status", {}).get("readyReplicas") or 0)
            rec["count"] += 1
        if inst == _AUTOSRE[0] and "vllm" in (meta.get("name") or ""):
            snap["vllm_util"] = _parse_vllm_util(it)
    return snap


def _deploy_snapshot_strict(retries: int = 3, delay: float = 10.0) -> dict[str, Any]:
    """A snapshot that refuses to conflate "cannot read" with "not deployed".

    The boot-time failure mode this closes (2026-07-08): the apiserver answered
    /readyz, then the mode command's own deploy read failed moments later in
    the boot storm, and the all-zeros fallback made `mode coder` refuse with
    "not deployed", leaving the box with no mode asserted at all.
    """
    last = ""
    for attempt in range(retries):
        r = _kubectl("get", "deploy", "-A", "-o", "json", timeout=30)
        if r.returncode == 0:
            try:
                json.loads(r.stdout)
            except ValueError, TypeError:
                last = "unparseable kubectl output"
            else:
                return _deploy_snapshot()
        else:
            last = (r.stderr or r.stdout).strip()[:200]
        if attempt < retries - 1:
            time.sleep(delay)
    raise SddcError(f"cannot read cluster deployments (after {retries} attempts): {last}")


def _mode_deployed(name: str, snap: dict[str, Any] | None = None) -> bool:
    s = snap if snap is not None else _deploy_snapshot()
    rel = {
        "coder": _AUTOSRE[0],
        "dedicated": _AUTOSRE[0],
        "imagegen": _IMAGEGEN[0],
        "splat": _SPLAT[0],
        "aidp": _AIDP[0],
    }.get(name)
    return bool(rel and s.get(rel, {}).get("count", 0) > 0)


def _active_mode(snap: dict[str, Any] | None = None) -> str:
    """Current mode from CLUSTER state (user-independent, reality over recorded intent).

    Order matters: splat/imagegen own the GPU when their pods run; meeting-scribe
    running means it coexists with the coding vLLM, which IS coder (shared) -
    dedicated requires scribe scaled to 0, so a running scribe is authoritative
    over a possibly-stale ConfigMap. With scribe down, the live vLLM gpu-util is
    the ground truth (0.78 dedicated vs 0.60 shared); the ConfigMap is the last
    resort if the util cannot be read.
    """
    s = snap if snap is not None else _deploy_snapshot()
    if s[_SPLAT[0]]["ready"] > 0:
        return "splat"
    if s[_AIDP[0]]["ready"] > 0:
        return "aidp"
    if s[_IMAGEGEN[0]]["ready"] > 0:
        return "imagegen"
    if s[_SCRIBE[0]]["ready"] > 0:
        return "coder"
    util = s.get("vllm_util")
    if util is not None:
        # aidp runs the vLLM at 0.40 (below the dedicated floor), so with its
        # data stack not yet ready the util alone cannot distinguish aidp-in-
        # progress from coder; the ConfigMap breaks that tie below.
        if util >= _DEDICATED_UTIL_FLOOR:
            return "dedicated"
        if _gpu_profile() == "aidp":
            return "aidp"
        return "coder"
    profile = _gpu_profile()
    if profile in ("dedicated", "aidp"):
        return profile
    return "coder"


def _is_switching(snap: dict[str, Any] | None = None) -> bool:
    """Transition hint: the coding vLLM is mid-rollout (desired replicas != ready)."""
    s = snap if snap is not None else _deploy_snapshot()
    a = s[_AUTOSRE[0]]
    return a["spec"] > 0 and a["ready"] < a["spec"]


def _mode_model() -> dict[str, object]:
    """The mode model the :4443 admin console renders from (so the UI is dynamic)."""
    snap = _deploy_snapshot()
    current = _active_mode(snap)
    return {
        "current": current,
        "switching": _is_switching(snap),
        "modes": [
            {
                "name": m.name,
                "label": m.label,
                "description": m.description,
                "active": m.name == current,
                "deployed": _mode_deployed(m.name, snap),
            }
            for m in _MODES
        ],
    }


def _show_modes() -> None:
    model = _mode_model()
    current = model["current"]
    click.echo("GB10 GPU modes (one heavy consumer at a time):\n")
    for m in model["modes"]:  # type: ignore[attr-defined]
        if not m["deployed"]:
            state = click.style("not deployed", fg="bright_black")
        elif m["active"]:
            state = click.style("ACTIVE", fg="green")
        else:
            state = click.style("available", fg="yellow")
        click.echo(f"  {m['name']:10s} {m['label']:18s} {state}")
    mem = _mem_available_gb()
    pids = _gpu_compute_pids()
    click.echo("")
    if mem is not None:
        click.echo(f"  MemAvailable: {mem:.1f} GiB   GPU compute procs: {len(pids)}")
    if model["switching"]:
        click.secho("\n  A mode switch is in progress (autosre latch not 'done').", fg="yellow")
    click.echo(f"\n  active: {current}. `sddc k3s mode <name>` to switch.")


@k3s.command("mode")
@click.argument("name", type=click.Choice(_CHOICES), required=False)
@click.option("--json", "json_out", is_flag=True, help="Emit the mode model as JSON.")
@click.option(
    "--min-free-gb",
    type=float,
    default=40.0,
    show_default=True,
    help="splat only: refuse to start unless at least this much memory is free after draining.",
)
@click.option(
    "--wait",
    "wait_seconds",
    type=int,
    default=120,
    show_default=True,
    help="splat only: max seconds to wait for the GPU to drain before starting.",
)
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def mode(name: str | None, json_out: bool, min_free_gb: float, wait_seconds: int, yes: bool) -> None:
    """Show or switch the GB10's GPU mode.

    With no NAME, prints each mode and which is active. With --json, prints the
    machine-readable model (used by the :4443 admin console). With a NAME, switches
    to it: the coding-stack modes (coder/dedicated/imagegen) delegate to the durable
    autosre latch; splat scales the GPU tenants down, drains, then starts splatfarm.
    """
    if json_out:
        click.echo(json.dumps(_mode_model()))
        return
    if name is None:
        _show_modes()
        return

    target = _ALIASES.get(name, name)
    # Strict read: a transient kubectl failure must surface as unreadable, not
    # as a false "not deployed" refusal (the 2026-07-08 boot-unit failure).
    if not _mode_deployed(target, _deploy_snapshot_strict()):
        raise SddcError(f"Mode '{target}' is not deployed on this cluster. Run `sddc k3s deploy` first.")
    if not yes and not click.confirm(f"Switch GB10 to '{target}' mode?", default=True):
        raise SddcError("Aborted.")

    _activate(target, min_free_gb, wait_seconds)
    click.secho(
        f"\n{target}: done. `sddc k3s mode` to confirm, `sddc k3s svc status` for pod readiness.",
        fg="green",
    )
