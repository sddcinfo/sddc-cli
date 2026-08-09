"""Per-deployment state store at ~/.sddc/blueprint-state/<deployment>/.

Atomic writes; flock for cross-process safety; checkpoint files written
*after* a workflow step succeeds so `apply --resume` can skip already-done
work and re-run from the first incomplete step.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any

STATE_ROOT = Path(os.environ.get("SDDC_BLUEPRINT_STATE_ROOT", str(Path.home() / ".sddc" / "blueprint-state")))


@dataclasses.dataclass
class DeploymentState:
    deployment_id: str
    blueprint_path: str
    inputs_hash: str
    created_at: float
    updated_at: float
    status: str  # "pending" | "applying" | "applied" | "failed" | "destroying" | "destroyed"
    completed_steps: list[str]
    last_error: str | None = None

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self), indent=2, sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> DeploymentState:
        d = json.loads(raw)
        return cls(**d)


def deployment_dir(deployment_id: str) -> Path:
    return STATE_ROOT / deployment_id


def init_deployment(
    deployment_id: str,
    *,
    blueprint_path: str,
    inputs_hash: str,
) -> DeploymentState:
    d = deployment_dir(deployment_id)
    d.mkdir(parents=True, exist_ok=True)
    d.chmod(0o700)
    state_path = d / "state.json"
    if state_path.exists():
        return DeploymentState.from_json(state_path.read_text())
    now = time.time()
    state = DeploymentState(
        deployment_id=deployment_id,
        blueprint_path=blueprint_path,
        inputs_hash=inputs_hash,
        created_at=now,
        updated_at=now,
        status="pending",
        completed_steps=[],
        last_error=None,
    )
    _atomic_write(state_path, state.to_json())
    return state


def load_state(deployment_id: str) -> DeploymentState | None:
    p = deployment_dir(deployment_id) / "state.json"
    if not p.exists():
        return None
    return DeploymentState.from_json(p.read_text())


def update_state(deployment_id: str, **fields: Any) -> DeploymentState:
    p = deployment_dir(deployment_id) / "state.json"
    with _flock(p):
        state = DeploymentState.from_json(p.read_text())
        for k, v in fields.items():
            setattr(state, k, v)
        state.updated_at = time.time()
        _atomic_write(p, state.to_json())
        return state


def mark_step_complete(deployment_id: str, step: str) -> DeploymentState:
    p = deployment_dir(deployment_id) / "state.json"
    cp = deployment_dir(deployment_id) / "checkpoints"
    cp.mkdir(parents=True, exist_ok=True)
    with _flock(p):
        state = DeploymentState.from_json(p.read_text())
        if step not in state.completed_steps:
            state.completed_steps.append(step)
        state.updated_at = time.time()
        _atomic_write(p, state.to_json())
        _atomic_write(cp / f"{step}.json", json.dumps({"step": step, "ts": state.updated_at}))
        return state


def is_step_complete(deployment_id: str, step: str) -> bool:
    state = load_state(deployment_id)
    if state is None:
        return False
    return step in state.completed_steps


def list_deployments() -> list[str]:
    if not STATE_ROOT.exists():
        return []
    return sorted(p.name for p in STATE_ROOT.iterdir() if (p / "state.json").exists())


def _atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    tmp.chmod(0o600)
    os.replace(tmp, path)


class _flock:
    def __init__(self, path: Path) -> None:
        self.lock_path = path.with_suffix(path.suffix + ".lock")
        self.lock_path.touch(exist_ok=True)
        self._fd: int | None = None

    def __enter__(self) -> _flock:
        self._fd = os.open(self.lock_path, os.O_RDWR)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None
