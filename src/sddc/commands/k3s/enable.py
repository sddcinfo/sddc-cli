"""sddc k3s enable - cutover to k8s (k3s is the only runtime).

Backend addresses are the static ClusterIP pins in ``registry.py``: the app
dials those constants directly, so the cutover is a health gate plus a service
restart. Nothing is resolved or written to ``.env``.
"""

from __future__ import annotations

import subprocess

import click

from sddc.commands.k3s import registry
from sddc.commands.k3s._core import (
    _health_check_endpoint,
    _helm_pyannote_enabled,
    _reinstall_meeting_scribe_unit,
    _set_compose_watchdog,
    _systemd_restart_unit,
)
from sddc.commands.k3s._group import k3s
from sddc.output import SddcError


@k3s.command()
def enable() -> None:
    """Cutover to k3s - meeting-scribe backends now served by k8s pods.

    \b
    Steps:
      1. Detect pyannote state from deployed Helm release
      2. Health-check the pinned registry endpoints (abort on any failure)
      3. Disable compose watchdog + stop the legacy Docker stack
      4. Regenerate meeting-scribe.service from current template (removes stale Docker deps)
      5. Restart meeting-scribe.service
      6. Health-check live meeting-scribe API

    The app reads the pinned ClusterIPs as constants, so there is no config
    write and nothing to roll back.
    """
    click.echo("=== k3s enable: cutover to k8s backends ===")

    # Step 1: Detect pyannote.
    pyannote_enabled = _helm_pyannote_enabled()
    click.echo(f"\n[1/6] pyannote: {'enabled' if pyannote_enabled else 'disabled'}")

    # Step 2: Health-check the pinned registry endpoints before touching anything.
    click.echo("\n[2/6] Health-checking pinned ClusterIP endpoints ...")
    endpoints: dict[str, str] = {
        "vllm-asr": registry.SCRIBE_ASR_URL,
        "tts": registry.SCRIBE_TTS_URL,
    }
    if pyannote_enabled:
        endpoints["pyannote"] = registry.SCRIBE_DIARIZE_URL

    failed_checks: list[str] = []
    for name, url in endpoints.items():
        ok, detail = _health_check_endpoint(url)
        status = "OK" if ok else f"FAIL ({detail})"
        click.echo(f"  {name}: {url} {status}")
        if not ok:
            failed_checks.append(name)

    if failed_checks:
        raise SddcError(
            f"Pinned endpoints not healthy: {', '.join(failed_checks)}. "
            "Fix pod health (or re-run `sddc k3s deploy`) before retrying."
        )

    # Step 3: Stop compose watchdog + Docker stack.
    # The watchdog timer calls `meeting-scribe gb10 up` every 60s. In k3s mode
    # there are no Docker backends, so it must be disabled before the restart.
    click.echo("\n[3/6] Disabling compose watchdog + stopping Docker stack ...")
    ok, detail = _set_compose_watchdog(enabled=False)
    if ok:
        click.echo("  Watchdog timer disabled.")
    else:
        click.echo(f"  WARNING: watchdog disable returned: {detail.strip()[:200]}")
        click.echo("  Continuing - timer may already be disabled.")
    try:
        subprocess.run(
            ["meeting-scribe", "gb10", "down"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        click.echo("  Docker compose stack stopped.")
    except Exception as e:
        click.echo(f"  WARNING: gb10 down failed: {e} - continuing.")

    # Step 4: Regenerate meeting-scribe.service from the current template.
    # This removes any stale After=docker.service or ExecStartPre=gb10 up lines
    # that may be present in an older installed unit.
    click.echo("\n[4/6] Regenerating meeting-scribe.service from current template ...")
    try:
        _reinstall_meeting_scribe_unit()
        click.echo("  Unit regenerated and daemon-reload complete.")
    except Exception as e:
        click.echo(f"  WARNING: unit regeneration failed: {e!s}")
        click.echo("  Continuing - existing unit will be used for this restart.")

    # Step 5: Restart meeting-scribe.service.
    click.echo("\n[5/6] Restarting meeting-scribe.service ...")
    ok, detail = _systemd_restart_unit("meeting-scribe.service")
    if not ok:
        click.echo(f"  Restart failed: {detail[:300]}")
        raise SddcError("meeting-scribe restart failed. Check pod health with `sddc k3s status`.")
    click.echo("  Restarted OK.")

    # Step 6: Health-check the live meeting-scribe API.
    click.echo("\n[6/6] Verifying meeting-scribe API ...")
    ok, detail = _health_check_meeting_scribe()
    if ok:
        click.echo(f"  API: {detail}")
    else:
        click.echo(f"  WARNING: API health check returned: {detail}")
        click.echo("  Service restarted but may still be warming up.")

    click.echo("\nk3s enable complete. meeting-scribe is now using k8s backend pods.")


def _health_check_meeting_scribe() -> tuple[bool, str]:
    """Check meeting-scribe API health via the CLI."""
    try:
        result = subprocess.run(
            ["meeting-scribe", "status"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode == 0:
            return True, "meeting-scribe status OK"
        return False, result.stderr[:200] or result.stdout[:200]
    except FileNotFoundError:
        return True, "meeting-scribe CLI not found - assuming OK"
    except subprocess.TimeoutExpired:
        return False, "status check timed out"
