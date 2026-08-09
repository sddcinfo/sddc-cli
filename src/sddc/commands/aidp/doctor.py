"""sddc aidp doctor - health + replicas-vs-marker coherence for the amd-gaming box."""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime

import click

from sddc.commands.aidp import _core
from sddc.commands.aidp._group import aidp

_UI_HOSTPORT = 9443
_STATUS_COLOR = {"OK": "green", "INFO": "cyan", "SKIP": "bright_black", "WARN": "yellow", "FAIL": "red"}


def _age_str(ts: str | None) -> str | None:
    """Human age ('12m', '3h', '2d') for an RFC3339 timestamp, or None."""
    if not ts:
        return None
    try:
        then = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    secs = (datetime.now(UTC) - then).total_seconds()
    if secs < 90:
        return f"{int(secs)}s"
    if secs < 5400:
        return f"{int(secs // 60)}m"
    if secs < 172800:
        return f"{int(secs // 3600)}h"
    return f"{int(secs // 86400)}d"


def _check_node_ready() -> tuple[str, str]:
    r = _core._kubectl(
        ["get", "nodes", "-o", "jsonpath={range .items[*]}{.status.conditions[?(@.type=='Ready')].status}{' '}{end}"]
    )
    if r.returncode != 0:
        return "FAIL", "kubectl get nodes failed"
    statuses = r.stdout.split()
    if statuses and all(s == "True" for s in statuses):
        return "OK", f"{len(statuses)} node(s) Ready"
    return "FAIL", f"node status: {r.stdout.strip() or 'unknown'}"


def _check_marker_coherence() -> tuple[str, str]:
    marker = _core.marker_present()
    gpu = _core.gpu_deployment_names()
    up = [d for d in gpu if _core.deployment_spec_replicas(d) > 0]
    if marker and up:
        return "OK", f"marker present, {len(up)}/{len(gpu)} GPU deploys up"
    if not marker and not up:
        return "OK", "marker absent, GPU tier parked (0 up)"
    if marker and not up:
        return "FAIL", "marker present but no GPU deploy scaled up (half-state; run `sddc aidp gpu resume`)"
    return "FAIL", f"marker absent but {len(up)} GPU deploy(s) up (run `sddc aidp gpu pause`)"


def _check_gpu_parked() -> tuple[str, str]:
    if _core.marker_present():
        return "INFO", "GPU tier resumed (marker present)"
    return "INFO", "GPU tier PARKED (marker absent) - resume with `sddc aidp gpu resume`"


def _check_nas() -> tuple[str, str]:
    active = _core._sudo("systemctl", "is-active", "mnt-aidp.automount")[1].strip() == "active"
    alive = _nas_sentinel_present()
    if active and alive:
        return "OK", "automount active, .nas-alive present"
    if active and not alive:
        return "WARN", "automount active but /mnt/aidp/.nas-alive missing (NAS not mounted yet)"
    return "FAIL", "mnt-aidp.automount not active (run `sddc aidp host install`)"


def _nas_sentinel_present() -> bool:
    # Touching the mountpoint triggers the automount; the sentinel confirms the
    # export actually mounted rather than an empty local dir shadowing it.
    return _core._sudo("test", "-f", "/mnt/aidp/.nas-alive")[0] == 0


def _cronjob_last_success(name_substr: str) -> tuple[str, str]:
    r = _core._kubectl(["get", "cronjob", "-n", _core.AIDP_NAMESPACE, "-o", "json"])
    if r.returncode != 0:
        return "SKIP", "no CronJobs (argo CronWorkflows or none)"
    try:
        items = json.loads(r.stdout).get("items", [])
    except ValueError, TypeError:
        return "SKIP", "unparseable CronJob list"
    for it in items:
        name = it.get("metadata", {}).get("name", "")
        if name_substr in name:
            age = _age_str(it.get("status", {}).get("lastSuccessfulTime"))
            if age is None:
                return "WARN", f"{name}: no successful run recorded yet"
            return "OK", f"{name}: last success {age} ago"
    return "SKIP", f"no CronJob matching {name_substr!r}"


def _check_vram() -> tuple[str, str]:
    free = _core.vram_free_mib()
    if free is None:
        return "SKIP", "nvidia-smi unreadable"
    if _core.marker_present() and free < _core.VRAM_FLOOR_MIB:
        return "WARN", f"{free} MiB free (< {_core.VRAM_FLOOR_MIB} floor)"
    return "OK", f"{free} MiB free"


def _check_ui() -> tuple[str, str]:
    try:
        with socket.create_connection(("127.0.0.1", _UI_HOSTPORT), timeout=3):
            return "OK", f"UI listening on :{_UI_HOSTPORT}"
    except OSError:
        return "FAIL", f"UI not reachable on 127.0.0.1:{_UI_HOSTPORT}"


def _check_podman_auto_update() -> tuple[str, str]:
    active = _core._sudo("systemctl", "is-active", "podman-auto-update.timer")[1].strip() == "active"
    if active:
        return "WARN", "podman-auto-update.timer ACTIVE (run `sddc aidp host install` to disable)"
    return "OK", "podman-auto-update.timer inactive"


@aidp.command("doctor")
def doctor() -> None:
    """Report aidp box health + coherence as a table (node, marker, NAS, VRAM, UI, ...)."""
    rows: list[tuple[str, str, str]] = []

    def add(check: str, result: tuple[str, str]) -> None:
        status, detail = result
        rows.append((check, status, detail))

    add("node Ready", _check_node_ready())
    add("marker/replicas coherence", _check_marker_coherence())
    add("GPU tier", _check_gpu_parked())
    add("NAS automount", _check_nas())
    add("reconcile last-success", _cronjob_last_success("reconcile"))
    add("pg-backup freshness", _cronjob_last_success("pg-backup"))
    add("unmirrored backlog", ("SKIP", "not probed (enable via aidp-ui /api)"))
    add("VRAM free", _check_vram())
    add("UI local probe", _check_ui())
    add("podman-auto-update", _check_podman_auto_update())

    width = max(len(c) for c, _, _ in rows)
    click.secho("=== aidp doctor ===", bold=True)
    worst_fail = False
    for check, status, detail in rows:
        color = _STATUS_COLOR.get(status, "white")
        click.echo(f"  {check.ljust(width)}  " + click.style(f"[{status}]", fg=color) + f" {detail}")
        if status == "FAIL":
            worst_fail = True
    if worst_fail:
        raise SystemExit(1)
