"""``sddc imagegen status`` - report the derived imagegen state."""

from __future__ import annotations

import click

from sddc.commands.imagegen import _core as c
from sddc.commands.imagegen._group import imagegen
from sddc.commands.imagegen.models import MODELS, models_root, spec_present


def _derived_state(t: c.Truth) -> str:
    if t.healthy:
        return "running"
    if t.mode == "shared" and t.phase == "done" and not t.replicas:
        return "shared (image-gen off)"
    if t.mode == "dedicated":
        return "coding (dedicated) mode"
    if t.gpu_vacated and not t.healthy:
        return "LIMBO: GPU vacated but SwarmUI pod not Ready (run `sddc imagegen up` to repair)"
    if t.phase.startswith("ig-up:"):
        return "LIMBO: GPU vacate interrupted (run `sddc imagegen up` to resume)"
    return f"unknown (mode={t.mode}, phase={t.phase})"


def _state_token(t: c.Truth) -> str:
    """A short machine pill token (vs the verbose human line `_derived_state`)."""
    if t.healthy:
        return "running"
    if t.mode == "shared" and t.phase == "done" and not t.replicas:
        return "off"
    if t.mode == "dedicated":
        return "dedicated"
    if (t.gpu_vacated and not t.healthy) or t.phase.startswith("ig-up:"):
        return "limbo"
    return "unknown"


def _models_status() -> list[dict]:
    root = models_root()
    out = []
    for name, spec in MODELS.items():
        out.append(
            {
                "name": name,
                "present": spec_present(root, spec),
                "repo": spec.repo_id,
                "gated": spec.gated,
            }
        )
    return out


def _collect_status(t: c.Truth) -> dict:
    return {
        "state": _state_token(t),
        "summary": _derived_state(t),
        "text": (
            f"autosre latch: mode={t.mode} phase={t.phase}  -  "
            f"replicas={t.replicas if t.replicas is not None else 'absent'}  -  "
            f"pod ready={t.ready}  -  {_derived_state(t)}"
        ),
        "mode": t.mode,
        "phase": t.phase,
        "replicas": t.replicas,
        "ready": t.ready,
        "healthy": t.healthy,
        "models": _models_status(),
    }


@imagegen.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit a machine-readable status object.")
def status(as_json: bool) -> None:
    """Show the autosre latch, the SwarmUI pod state, and downloaded models."""
    t = c.read_truth()
    if as_json:
        import json as _json

        click.echo(_json.dumps(_collect_status(t)))
        return
    click.echo(f"autosre latch:   mode={t.mode} phase={t.phase}")
    click.echo(f"imagegen replicas: {t.replicas if t.replicas is not None else 'absent'}")
    click.echo(f"pod ready:       {t.ready}")
    click.secho(f"state:           {_derived_state(t)}", bold=True)

    root = models_root()
    click.echo(f"\nmodels dir: {root}")
    for name, spec in MODELS.items():
        mark = "present" if spec_present(root, spec) else "missing"
        repo = spec.repo_id or "(unpinned)"
        suffix = " [gated]" if spec.gated else ""
        click.echo(f"  {name:16s} {mark:8s} ({repo}){suffix}")

    if t.healthy:
        c.print_access()
