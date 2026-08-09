"""GPU topology + utilization snapshot.

Maps every GPU process to its container and role and surfaces per-engine
vLLM metrics (running / queued requests, KV cache utilization, generation
throughput, MFU) so a single command answers "what is using the GPU
right now."

Sources:
  * ``nvidia-smi --query-gpu=...`` - card-level: SM / mem util,
                                             VRAM, power, temp, throttle
  * ``nvidia-smi pmon -s u -c 1`` - per-PID SM% sample
  * ``nvidia-smi --query-compute-apps`` - per-PID VRAM
  * ``/proc/<pid>/cgroup`` - PID → docker container id
  * ``docker ps`` - container id → name
  * ``http://<engine>/metrics`` - per-engine vLLM Prometheus
"""

from __future__ import annotations

import dataclasses
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from sddc import host_profile

# vLLM scrape targets. (label, url). Add new engines here as the stack grows.
# These are the pinned vLLM ClusterIPs (reachable from the host on single-node
# k3s), NOT host 127.0.0.1: on the appliance host :8010 is the aigw LiteLLM
# gateway (no vLLM /metrics -> 404), while the translate vLLM lives at the
# 10.96.0.30:8010 ClusterIP. Keep in sync with meeting-scribe cluster_ips.py.
_GB10_ENGINES: tuple[tuple[str, str], ...] = (
    ("autosre-translate", "http://10.96.0.30:8010/metrics"),
    ("scribe-asr", "http://10.96.0.23:8003/metrics"),
)
# linux-server (amd-gaming): scribe backends run in this host's own k3s at the
# pinned ClusterIPs (deploy/linux-server/scribe-backends.yaml), a different CIDR
# from the GB10 cluster. No shared autosre coder engine here.
_LINUX_SERVER_ENGINES: tuple[tuple[str, str], ...] = (
    ("scribe-asr", "http://10.43.200.3:8003/metrics"),
    ("scribe-translate", "http://10.43.200.11:8011/metrics"),
)


def _host_profile_name() -> str:
    """The effective host profile for engine/MFU selection. Delegates to the
    shared host_profile module (single source of truth). gpu-top is a read-only
    diagnostic, so a fail-closed misconfiguration falls back to the immutable
    identity rather than crashing the snapshot."""
    try:
        return host_profile.host_profile_name()
    except host_profile.HostProfileError:
        return host_profile._identity_profile()


def engines_for_host() -> tuple[tuple[str, str], ...]:
    return _LINUX_SERVER_ENGINES if _host_profile_name() == "linux-server" else _GB10_ENGINES


# Container-name → friendly role. Substring match, first hit wins. GB10 uses the
# k3s names vllm-local/vllm-asr; the linux-server k3s deployments are
# scribe-asr/scribe-translate (deploy/linux-server manifest).
ROLE_MAP: tuple[tuple[str, str], ...] = (
    ("vllm-local", "translate"),
    ("vllm-asr", "asr"),
    ("scribe-translate", "translate"),
    ("scribe-asr", "asr"),
    ("pyannote", "diarize"),
    ("tts", "tts"),
)

# GB10 peak FP8 dense FLOPs (used for MFU computation). 1 PFLOP/s @ FP8.
GB10_PEAK_FP8_FLOPS = 1.0e15


def peak_flops_for_host() -> float | None:
    """MFU denominator. GB10 has an FP8 peak; a linux-server 3080 Ti (sm_86) has
    NO FP8 tensor units, so return None and skip MFU rather than publish a
    wrong-denominator number."""
    return GB10_PEAK_FP8_FLOPS if _host_profile_name() != "linux-server" else None


# ── Card / process snapshot ────────────────────────────────────────────


@dataclass
class CardStats:
    sm_pct: int
    mem_io_pct: int
    vram_used_mb: int
    vram_total_mb: int
    temp_c: int | None
    power_w: float | None
    power_cap_w: float | None
    throttle_reasons: str  # comma-joined human reasons; "none" when idle

    @property
    def vram_free_mb(self) -> int:
        return max(0, self.vram_total_mb - self.vram_used_mb)

    @property
    def vram_pct(self) -> float:
        return (self.vram_used_mb / self.vram_total_mb * 100) if self.vram_total_mb else 0.0


@dataclass
class ProcRow:
    pid: int
    sm_pct: int | None  # None = pmon reported "-" (per-PID SM% not available)
    vram_mb: int
    container: str | None
    role: str
    cmd: str


# ``nvidia-smi pmon`` throttle-reason bitmask isn't surfaced on the
# query-gpu side as a friendly string - decode the few we care about.
_THROTTLE_BITS: tuple[tuple[str, str], ...] = (
    ("0x0000000000000001", "idle"),
    ("0x0000000000000002", "applications-clocks-setting"),
    ("0x0000000000000004", "sw-power-cap"),
    ("0x0000000000000008", "hw-slowdown"),
    ("0x0000000000000010", "sync-boost"),
    ("0x0000000000000020", "sw-thermal-slowdown"),
    ("0x0000000000000040", "hw-thermal-slowdown"),
    ("0x0000000000000080", "hw-power-brake"),
    ("0x0000000000000100", "display-clock-setting"),
)


def _decode_throttle(raw: str) -> str:
    raw = raw.strip()
    if not raw or raw == "[N/A]":
        return "n/a"
    try:
        bits = int(raw, 0)
    except ValueError:
        return raw
    if bits == 0:
        return "none"
    hits = [name for mask, name in _THROTTLE_BITS if bits & int(mask, 16)]
    return ",".join(hits) if hits else f"0x{bits:x}"


def _run(cmd: list[str], *, timeout: float = 5.0) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {res.stderr.strip()}")
    return res.stdout


def _safe_int(s: str, default: int = 0) -> int:
    s = s.strip()
    if not s or s == "[N/A]":
        return default
    try:
        return int(float(s))
    except ValueError:
        return default


def _safe_float(s: str) -> float | None:
    s = s.strip()
    if not s or s == "[N/A]":
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _unified_memory_total_mb() -> int:
    """Total system memory - GB10's unified pool is also the GPU pool."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 0


def collect_card(*, process_vram_mb: int | None = None) -> CardStats:
    """Single nvidia-smi call covering everything card-level.

    On GB10 ``--query-gpu=memory.used/total`` returns ``[N/A]`` because
    the GPU shares the system memory pool. When that happens we fall
    back to the sum of per-process VRAM (passed in by the caller from
    ``--query-compute-apps``) for "used" and ``MemTotal`` for "total" -
    which is actually the right number on a unified-memory device.
    """
    fields = (
        "utilization.gpu,utilization.memory,memory.used,memory.total,"
        "temperature.gpu,power.draw,power.limit,clocks_throttle_reasons.active"
    )
    out = _run(
        [
            "nvidia-smi",
            f"--query-gpu={fields}",
            "--format=csv,noheader,nounits",
            "--id=0",
        ]
    )
    parts = [p.strip() for p in out.strip().splitlines()[0].split(",")]
    while len(parts) < 8:
        parts.append("")

    used = _safe_int(parts[2])
    total = _safe_int(parts[3])
    if total == 0:  # GB10 unified-memory fallback
        total = _unified_memory_total_mb()
        if process_vram_mb is not None:
            used = process_vram_mb

    return CardStats(
        sm_pct=_safe_int(parts[0]),
        mem_io_pct=_safe_int(parts[1]),
        vram_used_mb=used,
        vram_total_mb=total,
        temp_c=_safe_int(parts[4]) or None,
        power_w=_safe_float(parts[5]),
        power_cap_w=_safe_float(parts[6]),
        throttle_reasons=_decode_throttle(parts[7]),
    )


def collect_pmon() -> dict[int, int | None]:
    """Return {pid: sm_pct} from a single ``nvidia-smi pmon -s u -c 1`` sample.

    ``sm_pct`` is ``None`` when pmon reports ``-`` for a PID: per-process SM% is
    not available for the big vLLM EngineCore processes on this GB10, so we keep
    that distinct from a real measured ``0`` instead of misreporting "0%".
    """
    try:
        out = _run(["nvidia-smi", "pmon", "-s", "u", "-c", "1"], timeout=5)
    except Exception:
        return {}
    sm: dict[int, int | None] = {}
    for line in out.splitlines():
        if not line or line.startswith("#"):
            continue
        cols = line.split()
        # Layout: gpu pid type sm mem enc dec jpg ofa command
        if len(cols) < 4:
            continue
        try:
            pid = int(cols[1])
        except ValueError:
            continue
        sm_raw = cols[3]
        sm[pid] = None if sm_raw in ("-", "") else _safe_int(sm_raw)
    return sm


def collect_compute_apps() -> dict[int, int]:
    """Return {pid: vram_mb} from ``--query-compute-apps``."""
    try:
        out = _run(
            [
                "nvidia-smi",
                "--query-compute-apps=pid,used_memory",
                "--format=csv,noheader,nounits",
            ]
        )
    except Exception:
        return {}
    rows: dict[int, int] = {}
    for line in out.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        rows[pid] = _safe_int(parts[1])
    return rows


# ── PID → container mapping ────────────────────────────────────────────


# cgroup container id, covering the k3s/containerd runtime
# (``cri-containerd-<id>.scope`` / ``crio-<id>``) AND legacy docker
# (``docker-<id>.scope`` / ``0::/docker/<id>``). The appliance is k3s/containerd,
# so the containerd form is the one that actually matches in production.
_CONTAINER_RE = re.compile(r"(?:cri-containerd-|crio-|docker[/-])([0-9a-f]{12,64})")


def _container_id_for_pid(pid: int) -> str | None:
    """Read ``/proc/<pid>/cgroup`` and pull the container id, if any.

    Returns None for host processes (no container cgroup).
    """
    try:
        text = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    m = _CONTAINER_RE.search(text)
    return m.group(1) if m else None


def _docker_id_to_name() -> dict[str, str]:
    """One ``docker ps`` call → {full_id: name} (legacy/dev docker runtime)."""
    try:
        out = _run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"])
    except Exception:
        return {}
    mapping: dict[str, str] = {}
    for line in out.strip().splitlines():
        cid, _, name = line.partition("\t")
        if cid and name:
            mapping[cid] = name
    return mapping


def _containerd_id_to_name() -> dict[str, str]:
    """One ``crictl ps`` call → {full_id: container_name} for the k3s/containerd
    runtime (the cgroup ids are ``cri-containerd-<id>``). The containerd socket
    is root-only, so this goes through ``sudo -n``; returns {} when unavailable
    (so a non-root / no-sudo caller degrades to host-role rows, never errors)."""
    for argv in (
        ["sudo", "-n", "crictl", "ps", "-o", "json"],
        ["crictl", "ps", "-o", "json"],
        ["sudo", "-n", "k3s", "crictl", "ps", "-o", "json"],
    ):
        try:
            out = _run(argv, timeout=6)
        except Exception:
            continue
        try:
            data = json.loads(out)
        except ValueError:
            continue
        mapping: dict[str, str] = {}
        for c in data.get("containers", []):
            cid = c.get("id") or ""
            name = (c.get("metadata") or {}).get("name") or ""
            if cid and name:
                mapping[cid] = name
        if mapping:
            return mapping
    return {}


def _role_for(container: str | None, cmd: str) -> str:
    if container:
        for needle, role in ROLE_MAP:
            if needle in container:
                return role
        return container
    if "meeting_scribe.server" in cmd or "meeting-scribe" in cmd:
        return "scribe-server"
    return "host"


def _proc_cmd(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        return raw.strip() or "?"
    except OSError:
        return "?"


def collect_processes() -> list[ProcRow]:
    sm = collect_pmon()
    vram = collect_compute_apps()
    pids = set(sm) | set(vram)
    if not pids:
        return []

    # Containerd (k3s, the appliance runtime) first, docker as a dev fallback.
    id_to_name = {**_docker_id_to_name(), **_containerd_id_to_name()}
    rows: list[ProcRow] = []
    for pid in sorted(pids, key=lambda p: -vram.get(p, 0)):
        cid = _container_id_for_pid(pid)
        cname: str | None = None
        if cid:
            # cgroup id may be the short form; match by prefix.
            for full_id, name in id_to_name.items():
                if full_id.startswith(cid) or cid.startswith(full_id[:12]):
                    cname = name
                    break
        cmd = _proc_cmd(pid)
        rows.append(
            ProcRow(
                pid=pid,
                sm_pct=sm.get(pid),
                vram_mb=vram.get(pid, 0),
                container=cname,
                role=_role_for(cname, cmd),
                cmd=cmd,
            )
        )
    return rows


# ── vLLM /metrics scraping ─────────────────────────────────────────────


# Counter samples we keep across ticks for rate calculation.
_ENGINE_HISTORY: dict[str, dict[str, Any]] = {}


def _parse_prom(text: str) -> dict[str, list[tuple[dict[str, str], float]]]:
    """Tiny Prometheus exposition parser (no buckets, no help/type tracking).

    Returns {metric_name: [(labels, value), ...]}.  Sufficient for the
    handful of vllm:* gauges/counters we care about.
    """
    out: dict[str, list[tuple[dict[str, str], float]]] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        # name{labels} value [timestamp]
        m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([^\s]+)", line)
        if not m:
            continue
        name, labels_raw, value_s = m.group(1), m.group(2) or "", m.group(3)
        try:
            value = float(value_s)
        except ValueError:
            continue
        labels: dict[str, str] = {}
        if labels_raw:
            for kv in re.finditer(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"', labels_raw):
                labels[kv.group(1)] = kv.group(2)
        out.setdefault(name, []).append((labels, value))
    return out


def _sum(metrics: dict, name: str) -> float:
    return sum(v for _, v in metrics.get(name, []))


def _first_label(metrics: dict, name: str, label: str) -> str | None:
    for labels, _ in metrics.get(name, []):
        if label in labels:
            return labels[label]
    return None


def _shorten_model_name(raw: str) -> str:
    """Pull a friendly name out of the full HF cache path vLLM reports.

    ``/data/.../models--Qwen--Qwen3.6-35B-A3B-FP8/snapshots/<sha>`` →
    ``Qwen/Qwen3.6-35B-A3B-FP8``. Falls back to the last path segment
    when the ``models--`` marker is missing (e.g., user passed a bare
    repo id to vllm serve).
    """
    for seg in raw.split("/"):
        if seg.startswith("models--"):
            return seg[len("models--") :].replace("--", "/")
    return raw.rsplit("/", 1)[-1]


def _histogram_quantile(metrics: dict, base: str, q: float) -> float | None:
    """Approximate quantile from Prometheus histogram buckets.

    Picks the first bucket whose cumulative count crosses q*total.
    Returns the bucket upper bound (in seconds for vLLM's TTFT/TPOT).
    """
    buckets: list[tuple[float, float]] = []  # (le, count)
    total = None
    for labels, value in metrics.get(f"{base}_bucket", []):
        le = labels.get("le")
        if le is None:
            continue
        if le == "+Inf":
            total = value
            continue
        try:
            buckets.append((float(le), value))
        except ValueError:
            continue
    if not buckets:
        return None
    if total is None:
        total = max(v for _, v in buckets)
    if total <= 0:
        return None
    target = q * total
    for le, c in sorted(buckets):
        if c >= target:
            return le
    return None


@dataclass
class EngineStats:
    name: str
    url: str
    reachable: bool
    model: str | None = None
    running: int = 0
    waiting: int = 0
    kv_pct: float = 0.0
    gen_tok_per_s: float | None = None  # delta-derived; None on first sample
    ttft_p50_ms: float | None = None
    tpot_p50_ms: float | None = None
    mfu_pct: float | None = None  # delta-derived; None on first sample
    error: str | None = None


def _scrape_engine(name: str, url: str, *, timeout: float = 1.0) -> EngineStats:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return EngineStats(name=name, url=url, reachable=False, error=str(e))
    return _engine_from_metrics(name, url, body)


def _engine_from_metrics(name: str, url: str, body: str) -> EngineStats:
    metrics = _parse_prom(body)
    model = _first_label(metrics, "vllm:num_requests_running", "model_name")
    if model:
        model = _shorten_model_name(model)

    running = int(_sum(metrics, "vllm:num_requests_running"))
    waiting = int(_sum(metrics, "vllm:num_requests_waiting"))
    kv_pct = _sum(metrics, "vllm:gpu_cache_usage_perc") * 100.0

    # Histograms for latency (vLLM publishes seconds, convert to ms).
    ttft = _histogram_quantile(metrics, "vllm:time_to_first_token_seconds", 0.5)
    tpot = _histogram_quantile(metrics, "vllm:time_per_output_token_seconds", 0.5)

    stats = EngineStats(
        name=name,
        url=url,
        reachable=True,
        model=model,
        running=running,
        waiting=waiting,
        kv_pct=round(kv_pct, 1),
        ttft_p50_ms=round(ttft * 1000, 1) if ttft else None,
        tpot_p50_ms=round(tpot * 1000, 1) if tpot else None,
    )

    # Rate calculations need a previous sample.
    now = time.monotonic()
    prev = _ENGINE_HISTORY.get(name)
    gen_total = _sum(metrics, "vllm:generation_tokens_total")
    flop_total = _sum(metrics, "vllm:estimated_flops_per_gpu_total")
    if prev:
        dt = now - prev["t"]
        if dt > 0.5:
            d_gen = gen_total - prev["gen"]
            d_flop = flop_total - prev["flop"]
            if d_gen >= 0:
                stats.gen_tok_per_s = round(d_gen / dt, 1)
            peak = peak_flops_for_host()
            if d_flop >= 0 and peak:
                stats.mfu_pct = round((d_flop / dt) / peak * 100, 1)
    _ENGINE_HISTORY[name] = {"t": now, "gen": gen_total, "flop": flop_total}
    return stats


def collect_engines(*, skip: bool = False) -> list[EngineStats]:
    if skip:
        return []
    return [_scrape_engine(name, url) for name, url in engines_for_host()]


# ── Topology bundle + serialization ────────────────────────────────────


@dataclass
class Topology:
    timestamp: float
    card: CardStats
    processes: list[ProcRow]
    engines: list[EngineStats]


def collect(*, skip_engines: bool = False) -> Topology:
    procs = collect_processes()
    proc_vram = sum(p.vram_mb for p in procs) if procs else None
    return Topology(
        timestamp=time.time(),
        card=collect_card(process_vram_mb=proc_vram),
        processes=procs,
        engines=collect_engines(skip=skip_engines),
    )


def to_dict(t: Topology) -> dict:
    return {
        "timestamp": t.timestamp,
        "card": dataclasses.asdict(t.card),
        "processes": [dataclasses.asdict(p) for p in t.processes],
        "engines": [dataclasses.asdict(e) for e in t.engines],
    }


# ── Human rendering ────────────────────────────────────────────────────


def _fmt_pwr(c: CardStats) -> str:
    if c.power_w is None:
        return "-"
    cap = f"/{c.power_cap_w:.0f}W" if c.power_cap_w else ""
    return f"{c.power_w:.0f}W{cap}"


def _fmt_mb(mb: int) -> str:
    if mb >= 1024:
        return f"{mb / 1024:.1f}G"
    return f"{mb}M"


def render_human(t: Topology) -> str:
    c = t.card
    lines: list[str] = []
    lines.append(
        f"GPU 0  SM {c.sm_pct:3d}%  memIO {c.mem_io_pct:3d}%  "
        f"VRAM {_fmt_mb(c.vram_used_mb)}/{_fmt_mb(c.vram_total_mb)} ({c.vram_pct:.0f}%)  "
        f"power {_fmt_pwr(c)}  temp {c.temp_c if c.temp_c is not None else '-'}°C  "
        f"throttle {c.throttle_reasons}"
    )
    lines.append("")
    lines.append(f"{'ROLE':<14} {'CONTAINER':<22} {'PID':>7}  {'SM%':>4}  {'VRAM':>7}  CMD")
    lines.append("─" * 96)
    if not t.processes:
        lines.append("  (no GPU processes)")
    for p in t.processes:
        cmd_short = p.cmd if len(p.cmd) <= 38 else p.cmd[:37] + "…"
        sm = f"{p.sm_pct:>3}%" if p.sm_pct is not None else "  -%"
        lines.append(f"{p.role:<14} {(p.container or '-'):<22} {p.pid:>7}  {sm}  {_fmt_mb(p.vram_mb):>7}  {cmd_short}")
    lines.append("")
    lines.append(
        f"{'ENGINE':<20} {'MODEL':<28} {'RUN':>3} {'WAIT':>4} {'KV%':>5} {'tok/s':>7} {'TTFT':>7} {'TPOT':>6} {'MFU%':>5}"
    )
    lines.append("─" * 96)
    if not t.engines:
        lines.append("  (engine scrape disabled)")
    for e in t.engines:
        if not e.reachable:
            lines.append(f"{e.name:<20} unreachable: {e.error or '?'}")
            continue
        model = e.model or "?"
        if len(model) > 26:
            model = model[:25] + "…"
        tok = f"{e.gen_tok_per_s:.1f}" if e.gen_tok_per_s is not None else "-"
        ttft = f"{e.ttft_p50_ms:.0f}ms" if e.ttft_p50_ms is not None else "-"
        tpot = f"{e.tpot_p50_ms:.1f}ms" if e.tpot_p50_ms is not None else "-"
        mfu = f"{e.mfu_pct:.1f}" if e.mfu_pct is not None else "-"
        lines.append(
            f"{e.name:<20} {model:<28} {e.running:>3} {e.waiting:>4} {e.kv_pct:>5.1f} "
            f"{tok:>7} {ttft:>7} {tpot:>6} {mfu:>5}"
        )
    return "\n".join(lines)


# ── Click wiring ───────────────────────────────────────────────────────


@click.group("gpu")
def gpu() -> None:
    """GPU topology + utilization."""


@gpu.command("top")
@click.option("--json", "json_mode", is_flag=True, help="Emit JSON instead of a human table.")
@click.option("--watch", is_flag=True, help="Refresh continuously until interrupted.")
@click.option("--interval", type=float, default=1.0, show_default=True, help="Watch refresh interval (s).")
@click.option("--no-engines", is_flag=True, help="Skip vLLM /metrics scraping.")
def gpu_top(json_mode: bool, watch: bool, interval: float, no_engines: bool) -> None:
    """Show what's actually using the GPU (per-process + per-engine).

    Pegged GPU? `sddc gpu top` tells you which process and which engine
    in one shot. `--watch` adds rolling tok/s and MFU derived from the
    delta between ticks.
    """
    if watch and json_mode:
        raise click.UsageError("--watch and --json are mutually exclusive (use --json without --watch).")

    if not watch:
        topo = collect(skip_engines=no_engines)
        if json_mode:
            click.echo(json.dumps(to_dict(topo), indent=2))
        else:
            click.echo(render_human(topo))
        return

    try:
        # Prime engine history so the first visible tick already has rates.
        if not no_engines:
            collect_engines()
            time.sleep(min(interval, 1.0))
        while True:
            topo = collect(skip_engines=no_engines)
            click.echo("\x1b[H\x1b[2J", nl=False)  # clear screen
            click.echo(render_human(topo))
            click.echo("\n(Ctrl-C to exit)")
            time.sleep(interval)
    except KeyboardInterrupt:
        click.echo("", err=False)
        sys.exit(0)
