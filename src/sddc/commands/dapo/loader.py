"""sddc dapo loader-boost - rescue / keep the EO image loader boosted.

Split out of the original single-file ``sddc.commands.dapo`` module
(one concern per file, ≤1000-line limit).

install-upgrade.sh is a self-checksumming script we must not patch; it
starts the EO image loader at a starved 2 CPU / 2 GiB. This codifies
the live cgroup boost as an idempotent, repeatable subcommand (no
manual ssh) - both a one-shot rescue for an already-running install and
a persistent re-applying watcher that survives the installer's RETRY
recreation.
"""

from __future__ import annotations

import click

from sddc.output import SddcError

from ._core import (
    DEFAULT_DAP_CLUSTER,
    LOADER_BOOST_CPUS,
    LOADER_BOOST_MEM_GIB,
    _boost_loader_now,
    _loader_boost_snippet,
    _loader_inspect,
    _runner_exec,
    _runner_type,
)
from ._group import dapo


@dapo.command(name="loader-boost")
@click.option("--cluster", default=DEFAULT_DAP_CLUSTER, show_default=True)
@click.option("--cpus", default=LOADER_BOOST_CPUS, show_default=True, type=int)
@click.option("--memory-gib", "mem_gib", default=LOADER_BOOST_MEM_GIB, show_default=True, type=int)
@click.option(
    "--watch",
    is_flag=True,
    help="Keep re-applying for --watch-secs (survives installer RETRY recreation; blocks).",
)
@click.option("--watch-secs", default=10800, show_default=True, type=int)
@click.option("--interval", default=3, show_default=True, type=int)
def loader_boost(
    cluster: str,
    cpus: int,
    mem_gib: int,
    watch: bool,
    watch_secs: int,
    interval: int,
) -> None:
    """Idempotently raise the EO image loader's CPU/mem cgroup limits.

    \b
    install-upgrade.sh self-checksums (cannot be patched) and starts the
    EO loader as `docker run -m 2g --cpus=2` - far too small for 126
    images / ~20 GB inside its readonly 2400 s cap (measured ~0.5
    img/min → 6 h / 32-of-126). cgroup CPU/mem are live-tunable, so
    `docker update` boosts the *running* loader with no restart (the
    in-flight load/push is preserved).

    One-shot (default): boost now if present + below target; no-op if
    absent or already boosted (safe anytime, any number of times).
    --watch: persistent re-applying loop - the installer's RETRY
    recreates the loader at the default limits, so a one-shot boost
    would be lost on retry. Detach this process (the codified
    equivalent of nohup) to keep a long install boosted in the
    background.
    """
    if _runner_type() != "virtual-machine":
        raise SddcError(
            "dap-runner is not a running VM - check `sddc dapo runner status`. "
            "loader-boost operates on the loader container inside the runner."
        )
    exists, ncpu, mem, state = _loader_inspect()
    click.echo(f"=== dapo loader-boost (cluster={cluster}) ===")
    if exists:
        click.echo(f"  loader present: state={state} cgroup={ncpu / 1e9:.0f} CPU / {mem // 1024**3} GiB")
    else:
        click.echo("  loader present: no (eo-images-loader not yet created)")

    changed, detail = _boost_loader_now(cpus, mem_gib)
    click.echo(f"  {'BOOSTED' if changed else 'no-op'}: {detail}")

    if not watch:
        return

    click.echo(
        f"  --watch: re-applying every {interval}s for {watch_secs}s "
        f"(target {cpus} CPU / {mem_gib} GiB; survives installer RETRY recreation)..."
    )
    snippet = _loader_boost_snippet(cpus, mem_gib, max_secs=watch_secs, interval=interval, background=False)
    ok, out, err = _runner_exec(snippet, exec_timeout=watch_secs + 120)
    if out.strip():
        click.echo(out.strip())
    if not ok:
        raise SddcError(f"loader-boost --watch ended abnormally: {err.strip()[:200]}")
    click.echo("  watch window elapsed.")
