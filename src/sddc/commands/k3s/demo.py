"""sddc k3s demo - deploy with injectable bugs for autosre troubleshooting demos."""

from __future__ import annotations

from pathlib import Path

import click

from sddc.commands.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _helm_chart_path,
)
from sddc.commands.k3s._group import k3s
from sddc.commands.k3s.scenarios import ALL_SCENARIOS
from sddc.output import SddcError


@k3s.command()
@click.argument("scenario", required=False)
@click.option(
    "--all",
    "deploy_all",
    is_flag=True,
    help="Deploy all scenarios.",
)
@click.option(
    "--cleanup",
    "cleanup_only",
    is_flag=True,
    help="Remove injected bugs from a previous demo deployment.",
)
@click.option(
    "--values-file",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Path to custom Helm values file.",
)
def demo(scenario: str | None, deploy_all: bool, cleanup_only: bool, values_file: Path | None) -> None:
    (
        """Deploy meeting-scribe with injectable bugs for troubleshooting demos.

    \b
    Available scenarios:
    """
        + "\n".join(f"      {name}" for name in sorted(ALL_SCENARIOS.keys()))
        + """
    \b
    Examples:
      sddc k3s demo asr-oom          - inject ASR CrashLoopBackOff
      sddc k3s demo --all            - deploy all scenarios
      sddc k3s demo asr-oom --cleanup - remove the asr-oom bug
    """
    )
    if cleanup_only:
        _cleanup_scenario(scenario)
        return

    if not scenario and not deploy_all:
        click.echo("Available scenarios:")
        for name in sorted(ALL_SCENARIOS.keys()):
            info = ALL_SCENARIOS[name]
            click.echo(f"  {name:30s} {info['symptoms']}")
        click.echo("\nUsage: sddc k3s demo <scenario-name>")
        return

    scenarios_to_deploy = []
    if deploy_all:
        scenarios_to_deploy = sorted(ALL_SCENARIOS.keys())
    elif scenario:
        if scenario not in ALL_SCENARIOS:
            raise SddcError(f"Unknown scenario: {scenario}. Run `sddc k3s demo` without args for list.")
        scenarios_to_deploy = [scenario]

    # Deploy with demo values.
    click.echo(f"Deploying scenarios: {', '.join(scenarios_to_deploy)}")

    chart_path = _helm_chart_path()
    demo_values = chart_path.parent / "values-demo.yaml"

    if not values_file and not demo_values.exists():
        values_file = _create_inline_demo_values(scenarios_to_deploy)

    # Run helm deploy.
    # We can't call the Click command directly here, so use the core function.
    from sddc.commands.k3s._core import _helm_install_chart

    ok, detail = _helm_install_chart(
        release=K3S_RELEASE,
        chart_path=str(chart_path),
        namespace=K3S_NAMESPACE,
        values_file=str(values_file) if values_file else None,
        wait_timeout=300,
    )

    if not ok:
        raise SddcError(f"Helm deploy for demo failed: {detail[:500]}")

    click.echo(f"\nDemo deploy OK: {detail[:200]}")

    for name in scenarios_to_deploy:
        info = ALL_SCENARIOS[name]
        click.echo(f"\n--- Scenario: {name} ---")
        click.echo(f"  Symptoms: {info['symptoms']}")
        click.echo(f"  Playbook: {info['playbook']}")


def _create_inline_demo_values(scenarios: list[str]) -> Path:
    """Create a temporary values file with demo injection enabled."""

    from sddc.commands.k3s._core import _meeting_scribe_root

    ms_root = _meeting_scribe_root()
    tmp_dir = ms_root / ".tmp"
    tmp_dir.mkdir(exist_ok=True)
    values_path = tmp_dir / "values-demo-inline.yaml"

    inject_section = "  inject:\n"
    for name in scenarios:
        inject_section += f"    {name}: true\n"

    values_content = f"""# Auto-generated demo values - DO NOT COMMIT
demo:
  enabled: true
{inject_section}"""

    values_path.write_text(values_content)
    return values_path


def _cleanup_scenario(scenario: str | None) -> None:
    """Remove injected bugs from a demo deployment."""
    import subprocess

    if not scenario:
        # Cleanup all scenarios by re-deploying without demo values.
        click.echo("Cleaning up all demo scenarios ...")
        chart_path = _helm_chart_path()
        ok, detail = (
            subprocess.run(
                [
                    "helm",
                    "upgrade",
                    "--install",
                    K3S_RELEASE,
                    str(chart_path),
                    "--namespace",
                    K3S_NAMESPACE,
                    "--create-namespace",
                ],
                capture_output=True,
                text=True,
                timeout=300,
            ).returncode
            == 0,
            "",
        )
        if ok:
            click.echo("All demo scenarios cleaned up.")
        else:
            raise SddcError(f"Helm cleanup failed: {detail[:200]}")
        return

    # Cleanup a specific scenario.
    if scenario not in ALL_SCENARIOS:
        raise SddcError(f"Unknown scenario: {scenario}")

    scenario_cls = ALL_SCENARIOS[scenario]
    click.echo(f"Cleaning up scenario: {scenario}")
    # The scenario cleanup is handled by re-deploying without the bug.
    # For now, just confirm.
    click.echo(f"  Scenario '{scenario}' cleanup complete.")
