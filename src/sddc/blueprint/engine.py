"""Blueprint execution engine - DAG plan + idempotent install/uninstall.

Execution model:
  1. parse + validate the blueprint
  2. resolve inputs (CLI args + inputs.yaml + node-type defaults)
  3. build a topology DAG from `requirements:` (target → source edges)
  4. topologically order the node_templates
  5. for each node in install order, for each interface op in the
     standard lifecycle (create → configure → start), look up the
     plugin via bindings, call it with a ctx dict (resolved properties,
     attributes from upstream nodes, deployment state)
  6. write a checkpoint per step; `--resume` skips already-completed
  7. on failure: record `last_error`, leave state at "failed"
  8. uninstall reverses the order (stop → delete)

Idempotency: every plugin op probes the live state before acting.
Re-running `apply` on an already-applied blueprint is a no-op.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sddc.blueprint.bindings import BindingError, PluginEntry, load_bindings, load_callable, resolve
from sddc.blueprint.parser import Blueprint
from sddc.blueprint.state import (
    init_deployment,
    is_step_complete,
    load_state,
    mark_step_complete,
    update_state,
)
from sddc.blueprint.validator import ValidationResult, validate
from sddc.output import SddcError

# Standard lifecycle operations the engine fires per node template.
INSTALL_OPS = ("create", "configure", "start")
UNINSTALL_OPS = ("stop", "delete")


@dataclasses.dataclass
class StepResult:
    node: str
    op: str
    skipped: bool
    error: str | None = None
    output: Any = None


@dataclasses.dataclass
class WorkflowResult:
    deployment_id: str
    steps: list[StepResult]
    success: bool


def _hash_inputs(inputs: dict[str, Any]) -> str:
    """Stable hash of the resolved inputs dict - used to detect input drift."""
    payload = json.dumps(inputs, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def plan(
    blueprint_path: Path | str,
    *,
    inputs: dict[str, Any] | None = None,
    types_root: Path | str | None = None,
) -> tuple[ValidationResult, list[str]]:
    """Validate + topologically order the blueprint. Returns (result, order).

    Raises SddcError if validation fails or the topology has a cycle.
    """
    bindings = load_bindings()
    result = validate(blueprint_path, types_root=types_root, bindings=bindings)
    if not result.ok:
        return result, []
    bp = result.blueprint
    assert bp is not None
    order = _topo_order(bp)
    return result, order


def apply_blueprint(
    blueprint_path: Path | str,
    *,
    deployment_id: str,
    inputs: dict[str, Any] | None = None,
    types_root: Path | str | None = None,
    confirm_reimage: bool = False,
    confirm_wipe: bool = False,
    resume: bool = False,
    dry_run: bool = False,
    log: Callable[..., object] = print,
) -> WorkflowResult:
    """Execute the install_workflow for `blueprint_path`. Idempotent.

    Args:
        confirm_reimage: required for any plugin op that triggers OS
            re-imaging or BIOS persistent change.
        confirm_wipe: required for any plugin op that wipes storage.
        resume: skip checkpointed steps.
        dry_run: parse + validate + plan only; no plugin calls.
    """
    inputs = inputs or {}
    inputs_hash = _hash_inputs(inputs)
    state = init_deployment(
        deployment_id,
        blueprint_path=str(Path(blueprint_path).resolve()),
        inputs_hash=inputs_hash,
    )

    result, order = plan(blueprint_path, inputs=inputs, types_root=types_root)
    if not result.ok:
        update_state(deployment_id, status="failed", last_error=f"validation failed: {len(result.errors)} error(s)")
        for e in result.errors:
            log(e.render())
        return WorkflowResult(deployment_id=deployment_id, steps=[], success=False)

    bp = result.blueprint
    assert bp is not None
    bindings = load_bindings()

    if dry_run:
        log(f"[dry-run] {len(order)} node(s) in install order: {' → '.join(order)}")
        return WorkflowResult(deployment_id=deployment_id, steps=[], success=True)

    update_state(deployment_id, status="applying", last_error=None)
    steps: list[StepResult] = []
    for node_name in order:
        for op in INSTALL_OPS:
            step_id = f"{node_name}.{op}"
            if resume and is_step_complete(deployment_id, step_id):
                steps.append(StepResult(node=node_name, op=op, skipped=True))
                continue
            sr = _run_step(
                bp,
                node_name=node_name,
                op=op,
                bindings=bindings,
                inputs=inputs,
                deployment_id=deployment_id,
                confirm_reimage=confirm_reimage,
                confirm_wipe=confirm_wipe,
                log=log,
            )
            steps.append(sr)
            if sr.error:
                update_state(deployment_id, status="failed", last_error=sr.error)
                return WorkflowResult(deployment_id=deployment_id, steps=steps, success=False)
            mark_step_complete(deployment_id, step_id)

    update_state(deployment_id, status="applied", last_error=None)
    return WorkflowResult(deployment_id=deployment_id, steps=steps, success=True)


def destroy_blueprint(
    blueprint_path: Path | str,
    *,
    deployment_id: str,
    inputs: dict[str, Any] | None = None,
    types_root: Path | str | None = None,
    confirm_reimage: bool = False,
    confirm_wipe: bool = False,
    log: Callable[..., object] = print,
) -> WorkflowResult:
    state = load_state(deployment_id)
    if state is None:
        raise SddcError(f"unknown deployment: {deployment_id}")
    inputs = inputs or {}
    bindings = load_bindings()
    result = validate(blueprint_path, types_root=types_root, bindings=bindings)
    if not result.ok:
        for e in result.errors:
            log(e.render())
        update_state(deployment_id, status="failed", last_error="validation failed")
        return WorkflowResult(deployment_id=deployment_id, steps=[], success=False)
    bp = result.blueprint
    assert bp is not None
    order = list(reversed(_topo_order(bp)))

    update_state(deployment_id, status="destroying", last_error=None)
    steps: list[StepResult] = []
    for node_name in order:
        for op in UNINSTALL_OPS:
            sr = _run_step(
                bp,
                node_name=node_name,
                op=op,
                bindings=bindings,
                inputs=inputs,
                deployment_id=deployment_id,
                confirm_reimage=confirm_reimage,
                confirm_wipe=confirm_wipe,
                log=log,
            )
            steps.append(sr)
            if sr.error:
                update_state(deployment_id, status="failed", last_error=sr.error)
                return WorkflowResult(deployment_id=deployment_id, steps=steps, success=False)
    update_state(deployment_id, status="destroyed", last_error=None)
    return WorkflowResult(deployment_id=deployment_id, steps=steps, success=True)


def _run_step(
    bp: Blueprint,
    *,
    node_name: str,
    op: str,
    bindings: dict[str, Any],
    inputs: dict[str, Any],
    deployment_id: str,
    confirm_reimage: bool,
    confirm_wipe: bool,
    log: Callable[..., object],
) -> StepResult:
    template = bp.node_templates[node_name]
    node_type = bp.node_types.get(template.type)
    impl = _resolve_op_implementation(template, node_type, op)
    if impl is None:
        return StepResult(node=node_name, op=op, skipped=True)

    try:
        entry: PluginEntry = resolve(impl, bindings)
        fn = load_callable(entry)
    except BindingError as e:
        return StepResult(node=node_name, op=op, skipped=False, error=str(e))

    ctx = {
        "deployment_id": deployment_id,
        "node_name": node_name,
        "node_type": template.type,
        "properties": dict(template.properties),
        "inputs": dict(inputs),
        "confirm_reimage": confirm_reimage,
        "confirm_wipe": confirm_wipe,
    }
    log(f"[{deployment_id}] {node_name}.{op} → {entry.logical_name}")
    try:
        out = fn(ctx)
    except Exception as e:
        return StepResult(node=node_name, op=op, skipped=False, error=f"{type(e).__name__}: {e}")
    return StepResult(node=node_name, op=op, skipped=False, output=out)


def _resolve_op_implementation(template, node_type, op: str) -> str | None:
    """Look up `Standard.<op>` impl: template wins over node_type."""
    for source in (template.interfaces, getattr(node_type, "interfaces", {}) if node_type else {}):
        std = (source or {}).get("Standard") or {}
        body = std.get(op)
        if isinstance(body, str):
            return body
        if isinstance(body, dict) and isinstance(body.get("implementation"), str):
            return body["implementation"]
    return None


def _topo_order(bp: Blueprint) -> list[str]:
    """Topological order - requirements (target) come before requirers (source)."""
    indeg: dict[str, int] = {n: 0 for n in bp.node_templates}
    rev: dict[str, set[str]] = {n: set() for n in bp.node_templates}
    for tname, tmpl in bp.node_templates.items():
        for req in tmpl.requirements:
            if not isinstance(req, dict):
                continue
            for rval in req.values():
                target = rval if isinstance(rval, str) else (rval.get("node") if isinstance(rval, dict) else None)
                if target and target in bp.node_templates:
                    rev[target].add(tname)
                    indeg[tname] += 1

    out: list[str] = []
    ready = [n for n, d in indeg.items() if d == 0]
    while ready:
        ready.sort()
        n = ready.pop(0)
        out.append(n)
        for child in sorted(rev[n]):
            indeg[child] -= 1
            if indeg[child] == 0:
                ready.append(child)
    if len(out) != len(bp.node_templates):
        raise SddcError("topological sort failed - graph has a cycle (validator should have caught this)")
    return out
