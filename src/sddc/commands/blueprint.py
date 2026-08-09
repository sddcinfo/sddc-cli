"""sddc blueprint - Click group for the in-house blueprint engine.

Subcommands:
  validate   - three-gate offline check
  plan       - DAG + topo order, no execution
  apply      - execute install_workflow
  destroy    - execute uninstall_workflow
  catalog    - list / pack / verify / sign blueprints
  state      - list / show / clear deployment state
  draft      - local Qwen authoring loop (Phase 2)
  explain    - Qwen summary of an existing blueprint (Phase 2)
  fix        - Qwen-driven repair of a failing blueprint (Phase 2)
  diff       - semantic diff between two blueprints (Phase 2)
  warmup     - prime local Qwen vLLM (Phase 2)
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import click
import yaml  # type: ignore[import-untyped]

from sddc.blueprint import cutover as cutover_mod
from sddc.blueprint.bindings import load_bindings
from sddc.blueprint.catalog import csar_digest, pack_csar, verify_csar
from sddc.blueprint.engine import apply_blueprint, destroy_blueprint
from sddc.blueprint.engine import plan as plan_blueprint
from sddc.blueprint.loop import draft as run_draft
from sddc.blueprint.loop import explain as run_explain
from sddc.blueprint.loop import fix as run_fix
from sddc.blueprint.qwen import QwenError
from sddc.blueprint.qwen import warmup as qwen_warmup
from sddc.blueprint.state import list_deployments, load_state
from sddc.blueprint.validator import validate as validate_blueprint
from sddc.output import SddcError

# blueprints/ is a bundled CLI asset at the repo root.
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_TYPES_ROOT = REPO_ROOT / "blueprints" / "types" / "sddc" / "1.0.0"
DEFAULT_CATALOG_ROOT = REPO_ROOT / "blueprints" / "catalog"


def _load_inputs(path: Path | None) -> dict:
    if path is None:
        return {}
    with Path(path).open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _print_errors(errors, json_mode: bool) -> None:
    if json_mode:
        payload = [{"code": e.code, "message": e.message, "pointer": e.pointer, "path": e.path} for e in errors]
        click.echo(json.dumps(payload, indent=2))
        return
    for e in errors:
        click.echo(e.render(), err=True)


@click.group()
def blueprint() -> None:
    """sddcinfo blueprint engine - TOSCA / cloudify_dsl_1_3."""


@blueprint.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--json", "json_mode", is_flag=True, help="Emit errors as JSON for tooling.")
def validate(path: Path, types_root: Path, json_mode: bool) -> None:
    """Three-gate validate (schema + semantic + bindings) - offline."""
    bindings = load_bindings()
    result = validate_blueprint(path, types_root=types_root, bindings=bindings)
    if not result.ok:
        _print_errors(result.errors, json_mode)
        raise click.exceptions.Exit(1)
    bp = result.blueprint
    assert bp is not None  # result.ok is True here ⇒ blueprint parsed
    if json_mode:
        click.echo(json.dumps({"ok": True, "node_templates": list(bp.node_templates.keys())}))
    else:
        click.echo(f"ok: {len(bp.node_templates)} node_template(s), {len(bp.node_types)} node_type(s)")


@blueprint.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-i", "--inputs", "inputs_path", type=click.Path(path_type=Path), default=None)
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--json", "json_mode", is_flag=True)
def plan(path: Path, inputs_path: Path | None, types_root: Path, json_mode: bool) -> None:
    """Validate + render the topological install order. No execution."""
    inputs = _load_inputs(inputs_path)
    result, order = plan_blueprint(path, inputs=inputs, types_root=types_root)
    if not result.ok:
        _print_errors(result.errors, json_mode)
        raise click.exceptions.Exit(1)
    if json_mode:
        click.echo(json.dumps({"ok": True, "order": order, "inputs": inputs}, indent=2))
    else:
        click.echo("install order:")
        for i, n in enumerate(order, 1):
            click.echo(f"  {i:>3}. {n}")


@blueprint.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-i", "--inputs", "inputs_path", type=click.Path(path_type=Path), default=None)
@click.option("--deployment-id", default=None, help="Override; default = uuid4.")
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--confirm-reimage", is_flag=True, help="Authorize OS/BIOS persistent change.")
@click.option("--confirm-wipe", is_flag=True, help="Authorize storage wipe.")
@click.option("--resume", is_flag=True, help="Skip checkpointed steps.")
@click.option("--dry-run", is_flag=True, help="Plan only; do not call plugins.")
def apply(path, inputs_path, deployment_id, types_root, confirm_reimage, confirm_wipe, resume, dry_run):
    """Execute the install workflow against an existing or new deployment."""
    inputs = _load_inputs(inputs_path)
    deployment_id = deployment_id or f"deploy-{uuid.uuid4().hex[:12]}"
    res = apply_blueprint(
        path,
        deployment_id=deployment_id,
        inputs=inputs,
        types_root=types_root,
        confirm_reimage=confirm_reimage,
        confirm_wipe=confirm_wipe,
        resume=resume,
        dry_run=dry_run,
        log=click.echo,
    )
    if not res.success:
        click.echo(
            f"FAILED: deployment {res.deployment_id} (see ~/.sddc/blueprint-state/{res.deployment_id}/)", err=True
        )
        raise click.exceptions.Exit(1)
    click.echo(f"applied: {res.deployment_id} ({len(res.steps)} steps)")


@blueprint.command()
@click.argument("deployment_id")
@click.option("-i", "--inputs", "inputs_path", type=click.Path(path_type=Path), default=None)
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--confirm-reimage", is_flag=True)
@click.option("--confirm-wipe", is_flag=True)
def destroy(deployment_id, inputs_path, types_root, confirm_reimage, confirm_wipe):
    """Execute the uninstall workflow for an existing deployment."""
    state = load_state(deployment_id)
    if state is None:
        raise click.ClickException(f"unknown deployment: {deployment_id}")
    inputs = _load_inputs(inputs_path)
    res = destroy_blueprint(
        state.blueprint_path,
        deployment_id=deployment_id,
        inputs=inputs,
        types_root=types_root,
        confirm_reimage=confirm_reimage,
        confirm_wipe=confirm_wipe,
        log=click.echo,
    )
    if not res.success:
        click.echo(f"FAILED: destroy {res.deployment_id}", err=True)
        raise click.exceptions.Exit(1)
    click.echo(f"destroyed: {res.deployment_id}")


# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


@blueprint.group()
def state() -> None:
    """Inspect deployment state."""


@state.command(name="ls")
def state_ls():
    """List all known deployments."""
    for did in list_deployments():
        s = load_state(did)
        if s is None:
            continue
        click.echo(f"{did}\t{s.status}\t{s.blueprint_path}")


@state.command(name="show")
@click.argument("deployment_id")
def state_show(deployment_id: str):
    """Show the state.json for a deployment."""
    s = load_state(deployment_id)
    if s is None:
        raise click.ClickException(f"unknown deployment: {deployment_id}")
    click.echo(s.to_json())


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------


@blueprint.group()
def catalog() -> None:
    """Browse / pack / verify the blueprint catalog."""


@catalog.command(name="ls")
@click.option(
    "--root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_CATALOG_ROOT,
    show_default=True,
)
def catalog_ls(root: Path):
    """List blueprints in the local catalog."""
    if not root.exists():
        click.echo("(empty catalog)")
        return
    for slug_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for ver_dir in sorted(p for p in slug_dir.iterdir() if p.is_dir()):
            entry = ver_dir / "service-template.yaml"
            mark = "✓" if entry.exists() else "-"
            click.echo(f"  {mark}  {slug_dir.name}@{ver_dir.name}")


@catalog.command(name="pack")
@click.argument("blueprint_dir", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("-o", "--output", "out_path", type=click.Path(path_type=Path), required=True)
def catalog_pack(blueprint_dir: Path, out_path: Path):
    """Produce a deterministic CSAR from a blueprint directory."""
    out = pack_csar(blueprint_dir, out_path)
    digest = csar_digest(out)
    click.echo(f"wrote: {out}")
    click.echo(f"sha256: {digest}")


@catalog.command(name="verify")
@click.argument("csar_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--public-key", default=None, help="cosign public key (optional).")
def catalog_verify(csar_path: Path, public_key: str | None):
    """Verify a CSAR's manifest digests and (optionally) signature."""
    try:
        verify_csar(csar_path, public_key=public_key)
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo("ok")


# ---------------------------------------------------------------------------
# Authoring loop (Phase 2): local Qwen 3.6 - no MCP
# ---------------------------------------------------------------------------


@blueprint.command()
@click.option("--intent", required=True, help="Natural-language description of the blueprint to draft.")
@click.option("--facts", "facts_json", default="", help="Optional JSON cluster facts (live state).")
@click.option("--url", default="http://localhost:8010", show_default=True)
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--no-warmup", "no_warmup", is_flag=True, help="Skip the local-Qwen warmup probe.")
@click.option("--max-iter", type=int, default=5, show_default=True)
@click.option("--wall-clock-s", type=int, default=600, show_default=True)
@click.option("--json", "json_mode", is_flag=True)
def draft(intent, facts_json, url, types_root, no_warmup, max_iter, wall_clock_s, json_mode):
    """Generate a blueprint from intent using the local Qwen 3.6 (no MCP)."""
    try:
        res = run_draft(
            intent,
            facts_json=facts_json,
            url=url,
            types_root=types_root,
            wall_clock_s=wall_clock_s,
            max_iter=max_iter,
            do_warmup=not no_warmup,
            log=click.echo,
        )
    except QwenError as e:
        raise click.ClickException(str(e))
    if json_mode:
        click.echo(
            json.dumps(
                {
                    "success": res.success,
                    "final_path": str(res.final_path) if res.final_path else None,
                    "iterations": len(res.iterations),
                    "wall_ms": res.wall_ms,
                    "summary_path": str(res.summary_path) if res.summary_path else None,
                    "transcript_path": str(res.transcript_path) if res.transcript_path else None,
                    "mode_per_iter": ["on" if it.reasoning else "off" for it in res.iterations],
                },
                indent=2,
            )
        )
    else:
        if res.success:
            click.echo(f"clean: {res.final_path}")
        else:
            click.echo(f"FAILED after {len(res.iterations)} iterations; see {res.summary_path}", err=True)
            raise click.exceptions.Exit(1)


@blueprint.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--url", default="http://localhost:8010", show_default=True)
def explain(path: Path, url: str):
    """Plain-English summary via local Qwen (reasoning off)."""
    try:
        click.echo(run_explain(path, url=url))
    except QwenError as e:
        raise click.ClickException(str(e))


@blueprint.command()
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
@click.option("--url", default="http://localhost:8010", show_default=True)
def fix(path: Path, types_root: Path, url: str):
    """Validate + propose a fix via local Qwen. Writes <path>.fix-N.yaml; never overwrites."""
    try:
        fix_path, remaining = run_fix(path, types_root=types_root, url=url)
    except QwenError as exc:
        raise click.ClickException(str(exc)) from exc
    if fix_path is None:
        click.echo("nothing to fix - input validates clean")
        return
    click.echo(f"wrote: {fix_path}")
    if remaining:
        click.echo(f"  {len(remaining)} error(s) remain after fix:", err=True)
        for e in remaining:
            click.echo(f"    {e.render()}", err=True)
        raise click.exceptions.Exit(1)
    click.echo("  candidate validates clean")


@blueprint.command()
@click.option("--url", default="http://localhost:8010", show_default=True)
@click.option("--max-wait-s", type=int, default=480, show_default=True)
def warmup(url: str, max_wait_s: int):
    """Probe + warm up the local Qwen vLLM endpoint (cold-boot ~7 min)."""
    try:
        model_id = qwen_warmup(url, max_wait_s=max_wait_s)
    except QwenError as e:
        raise click.ClickException(str(e))
    click.echo(f"ready: {model_id} at {url}")


# ---------------------------------------------------------------------------
# Production cutover ceremony (Phase 5)
# ---------------------------------------------------------------------------


@blueprint.group(name="dap-cutover")
def dap_cutover():
    """Five-step `--proceed`-gated production cutover ceremony."""


@dap_cutover.command(name="status")
@click.argument("deployment_id")
def cutover_status(deployment_id: str):
    """Show per-step completion for a cutover deployment."""
    s = cutover_mod.status(deployment_id)
    click.echo(json.dumps(s, indent=2))


@dap_cutover.command(name="import")
@click.argument("deployment_id")
@click.argument("blueprint_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "-i",
    "--inputs",
    "inputs_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional inputs.yaml describing the observed cluster state.",
)
def cutover_import(deployment_id: str, blueprint_path: Path, inputs_path: Path | None):
    """Step 1 - read-only: register the deployment, record observed state."""
    inputs = _load_inputs(inputs_path)
    try:
        marker = cutover_mod.import_step(
            deployment_id=deployment_id,
            blueprint_path=str(blueprint_path),
            observed_inputs=inputs,
        )
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo(f"imported: {marker}")


@dap_cutover.command(name="dry-run-reconcile")
@click.argument("deployment_id")
@click.argument("blueprint_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("-i", "--inputs", "inputs_path", type=click.Path(path_type=Path), required=True)
@click.option(
    "--types-root",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=DEFAULT_TYPES_ROOT,
    show_default=True,
)
def cutover_dry_run(deployment_id: str, blueprint_path: Path, inputs_path: Path, types_root: Path):
    """Step 2 - engine plan only; expected output is a no-op."""
    inputs = _load_inputs(inputs_path)
    try:
        marker = cutover_mod.dry_run_reconcile(
            deployment_id=deployment_id,
            blueprint_path=blueprint_path,
            inputs=inputs,
            types_root=types_root,
        )
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo(f"dry_run_passed: {marker}")


@dap_cutover.command(name="take-ownership")
@click.argument("deployment_id")
@click.option("--talosconfig", type=click.Path(path_type=Path), default=None)
@click.option("--kubeconfig", type=click.Path(path_type=Path), default=None)
@click.option("--linstor-creds", type=click.Path(path_type=Path), default=None)
@click.option("--proceed", is_flag=True, help="Required to actually take ownership.")
def cutover_take_ownership(deployment_id, talosconfig, kubeconfig, linstor_creds, proceed):
    """Step 3 - atomically stash cluster credentials. Reversible until step 4."""
    creds: dict[str, str] = {}
    if talosconfig:
        creds["talosconfig"] = str(talosconfig)
    if kubeconfig:
        creds["kubeconfig"] = str(kubeconfig)
    if linstor_creds:
        creds["linstor_creds"] = str(linstor_creds)
    if not creds:
        raise click.ClickException("at least one credential path must be supplied")
    try:
        marker = cutover_mod.take_ownership(
            deployment_id=deployment_id,
            credential_paths=creds,
            proceed=proceed,
        )
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo(f"owned: {marker}")


@dap_cutover.command(name="release-ownership")
@click.argument("deployment_id")
def cutover_release_ownership(deployment_id: str):
    """Reverse take-ownership while still in the read-only window."""
    try:
        cutover_mod.release_ownership(deployment_id=deployment_id)
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo("ownership released")


@dap_cutover.command(name="enable-write-ops")
@click.argument("deployment_id")
@click.option("--proceed", is_flag=True, help="Required to unlock apply.")
def cutover_enable_write_ops(deployment_id: str, proceed: bool):
    """Step 4 - unlock `sddc blueprint apply` on this deployment."""
    try:
        marker = cutover_mod.enable_write_ops(deployment_id=deployment_id, proceed=proceed)
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo(f"write_ops_enabled: {marker}")


@dap_cutover.command(name="verify")
@click.argument("deployment_id")
@click.option("--proceed", is_flag=True, help="Required to record verify completion.")
def cutover_verify(deployment_id: str, proceed: bool):
    """Step 5 - non-destructive smoke test, last gate before live ops."""
    try:
        marker = cutover_mod.verify(deployment_id=deployment_id, proceed=proceed)
    except SddcError as e:
        raise click.ClickException(str(e))
    click.echo(f"verified: {marker}")
