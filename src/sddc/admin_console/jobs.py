"""Durable mutating-job runner for the GB10 admin console.

Mutating operations (firmware apply, apt ensure, upgrade, k3s, provisioning) are
launched as their **own transient systemd units** via ``systemd-run --user`` so
they live in a cgroup OUTSIDE the console service. A console restart/crash/stop
therefore does NOT kill an in-flight job; the UI re-attaches by enumerating the
``sddc-admin-job-*`` units + persisted metadata.

Terminal-state rule: a job's verdict is the unit's recorded ``Result`` /
``ExecMainStatus`` (via ``systemctl --user show``), persisted to metadata the
first time we observe it (so it survives ``--collect`` reaping the unit). If
metadata exists but the unit is gone and no terminal status was ever recorded,
the job is reported ``interrupted`` (never silently "succeeded").

Serialization: mutating jobs that touch shared resources (dpkg, k3s, GPU mode,
NetworkManager, systemd) are single-flighted. The console is one process, so an
in-process lock guards check-and-launch, and a persisted ``active-mutating``
pointer makes the running job visible across a console restart (a second request
gets ``409 busy`` with the running job's id).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from sddc.admin_console import probes
from sddc.admin_console.auth import console_dir
from sddc.tools import systemd_user

logger = logging.getLogger(__name__)

JOB_UNIT_PREFIX = "sddc-admin-job-"
_RUNNING_STATES = {"active", "activating", "reloading", "deactivating"}


class JobBusy(Exception):
    """A mutating job is already running; carries the running job's id."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"a mutating job is already running: {job_id}")
        self.job_id = job_id


class JobLaunchError(Exception):
    """systemd-run failed to start the transient unit."""


def jobs_dir() -> Path:
    d = console_dir() / "jobs"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _active_pointer() -> Path:
    return jobs_dir() / "active-mutating"


def _meta_path(job_id: str) -> Path:
    return jobs_dir() / job_id / "meta.json"


def unit_name(job_id: str) -> str:
    return f"{JOB_UNIT_PREFIX}{job_id}.service"


def _systemd_run(unit: str, argv: list[str]) -> tuple[int, str, str]:
    """Launch ``argv`` as a transient user unit. Returns (rc, stdout, stderr).

    ``--collect`` reaps the unit once finished; we read its Result before then.
    Pinned PATH so the job's ``sddc``/``autosre``/``kubectl`` resolve.
    """
    cmd = [
        "systemd-run",
        "--user",
        f"--unit={unit}",
        "--collect",
        f"--setenv=PATH={systemd_user.default_path_env()}",
        "--",
        *argv,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


@dataclass
class JobRecord:
    id: str
    unit: str
    argv: list[str]
    label: str
    mutating: bool
    started_at: float
    status: str  # running | succeeded | failed | interrupted

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "unit": self.unit,
            "argv": self.argv,
            "label": self.label,
            "mutating": self.mutating,
            "started_at": self.started_at,
            "status": self.status,
        }


class JobRunner:
    """Owns the transient-unit lifecycle + the single-flight mutating lock."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()

    # ── persistence ────────────────────────────────────────────────

    def _write_meta(self, rec: JobRecord) -> None:
        p = _meta_path(rec.id)
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(rec.to_dict()), encoding="utf-8")
        os.replace(tmp, p)

    def _read_meta(self, job_id: str) -> JobRecord | None:
        try:
            data = json.loads(_meta_path(job_id).read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        try:
            return JobRecord(
                id=data["id"],
                unit=data["unit"],
                argv=list(data["argv"]),
                label=data["label"],
                mutating=bool(data["mutating"]),
                started_at=float(data["started_at"]),
                status=str(data["status"]),
            )
        except KeyError, TypeError, ValueError:
            return None

    # ── status (terminal-state rule) ───────────────────────────────

    def _resolve_status(self, rec: JobRecord) -> str:
        """Compute + persist the live status from the unit, applying the rule."""
        if rec.status in ("succeeded", "failed", "interrupted"):
            return rec.status  # terminal already recorded
        props = systemd_user.show(rec.unit, "ActiveState", "SubState", "Result", "ExecMainStatus", "LoadState")
        active = props.get("ActiveState", "")
        if active in _RUNNING_STATES:
            return "running"
        load = props.get("LoadState", "")
        if not props or load == "not-found" or active == "":
            # Unit gone and we never recorded a terminal status -> interrupted.
            rec.status = "interrupted"
            self._write_meta(rec)
            return rec.status
        # Inactive/failed: derive verdict from Result + exit code.
        result = props.get("Result", "")
        exit_status = props.get("ExecMainStatus", "")
        ok = result == "success" and exit_status in ("0", "")
        rec.status = "succeeded" if ok else "failed"
        self._write_meta(rec)
        return rec.status

    def status(self, job_id: str) -> JobRecord | None:
        rec = self._read_meta(job_id)
        if rec is None:
            return None
        rec.status = self._resolve_status(rec)
        return rec

    def list(self) -> list[JobRecord]:
        out: list[JobRecord] = []
        for child in sorted(jobs_dir().iterdir()):
            if child.is_dir() and (child / "meta.json").exists():
                rec = self.status(child.name)
                if rec is not None:
                    out.append(rec)
        return out

    # ── single-flight mutating pointer ─────────────────────────────

    def _active_mutating(self) -> str | None:
        try:
            jid = _active_pointer().read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not jid:
            return None
        rec = self.status(jid)
        if rec is not None and rec.status == "running":
            return jid
        # Stale pointer: the job finished (possibly while the console was down).
        return None

    def _set_active(self, job_id: str) -> None:
        _active_pointer().write_text(job_id, encoding="utf-8")

    # ── launch ─────────────────────────────────────────────────────

    async def start(self, argv: list[str], *, label: str, mutating: bool) -> JobRecord:
        """Launch a job as a transient unit. Raises JobBusy / JobLaunchError."""
        if mutating:
            async with self._lock:
                running = self._active_mutating()
                if running is not None:
                    raise JobBusy(running)
                rec = self._launch(argv, label=label, mutating=True)
                self._set_active(rec.id)
                return rec
        return self._launch(argv, label=label, mutating=False)

    def _launch(self, argv: list[str], *, label: str, mutating: bool) -> JobRecord:
        # A leading bare `sddc` must run the console's OWN sddc, not a stale one
        # first on PATH (see probes.sddc_bin), so jobs match the running console.
        argv = probes.resolve_sddc(argv)
        job_id = secrets.token_hex(6)
        unit = unit_name(job_id)
        rec = JobRecord(
            id=job_id,
            unit=unit,
            argv=list(argv),
            label=label,
            mutating=mutating,
            started_at=time.time(),
            status="running",
        )
        self._write_meta(rec)
        rc, _out, err = _systemd_run(unit, argv)
        if rc != 0:
            rec.status = "failed"
            self._write_meta(rec)
            raise JobLaunchError(f"systemd-run failed for {unit}: {err[:300]}")
        return rec
