"""`sddc scribe mode`: transactional GPU ownership for meeting-scribe on a
linux-server. Verbs are thin wrappers over the failure-atomic transaction in
_txn (journal-first, drain-fenced lease, rollback, restore-per-journal)."""

from __future__ import annotations

import json as _json

import click

from sddc.commands.scribe import _txn
from sddc.host_profile import LINUX_SERVER, require_host


def _log(msg: str) -> None:
    click.secho(f"  {msg}", fg="cyan")


@click.group()
def mode() -> None:
    """Switch the box GPU to (or from) meeting-scribe, failure-atomic.

    The GB10 uses `sddc k3s mode`; this is the linux-server path, where GPU
    arbitration is the box flock broker shared with aidp (not the autosre latch).
    """


@mode.command("on")
@click.option(
    "--drain-wait",
    default=60,
    show_default=True,
    help="Seconds to wait for the GPU to drain (acquire-side fence) before starting backends.",
)
@click.option(
    "--keep-failed",
    is_flag=True,
    help="On failure, leave the partial state for diagnosis instead of rolling back.",
)
def mode_on(drain_wait: int, keep_failed: bool) -> None:
    """Make meeting-scribe the sole GPU tenant (pauses aidp, drain-fenced lease)."""
    require_host(LINUX_SERVER, feature="sddc scribe mode on")
    ops = _txn.default_ops(drain_wait=drain_wait, log=_log)
    for note in _txn.preflight(ops):
        click.secho(f"  note: {note}", fg="yellow")
    try:
        _txn.turn_on(ops, _txn.Journal(), keep_failed=keep_failed)
    except _txn.ScribeModeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.secho("scribe mode: ON", fg="green", bold=True)


@mode.command("off")
def mode_off() -> None:
    """Release scribe's GPU ownership, restoring only tenants active before `on`."""
    require_host(LINUX_SERVER, feature="sddc scribe mode off")
    ops = _txn.default_ops(log=_log)
    _txn.turn_off(ops, _txn.Journal())
    click.secho("scribe mode: OFF", fg="green", bold=True)


@mode.command("ensure")
@click.option("--drain-wait", default=60, show_default=True)
def mode_ensure(drain_wait: int) -> None:
    """Boot reconciler: converge to the journalled target (default scribe)."""
    require_host(LINUX_SERVER, feature="sddc scribe mode ensure")
    ops = _txn.default_ops(drain_wait=drain_wait, log=_log)
    try:
        _txn.ensure(ops, _txn.Journal())
    except _txn.ScribeModeError as exc:
        raise click.ClickException(str(exc)) from exc
    click.secho("scribe mode: ensured", fg="green")


@mode.command("status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def mode_status(as_json: bool) -> None:
    """Report GPU lease holder, backend health, and the journalled mode."""
    st = _txn.status(_txn.default_ops(), _txn.Journal())
    if as_json:
        click.echo(_json.dumps(st, indent=2))
        return
    owns = st["scribe_owns_gpu"]
    click.secho(f"GPU lease holder: {st['lease_holder'] or '(free)'}", fg="green" if owns else "yellow")
    click.echo(f"scribe owns GPU:  {owns}")
    click.echo(f"backends:         {'ok' if st['models_ok'] else st['models_detail']}")
    click.echo(f"replicas:         {st['replicas']}")
    click.echo(f"journalled mode:  {st['journal_phase'] or '(none)'}")
