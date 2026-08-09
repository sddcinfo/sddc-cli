"""CLI smoke tests: every group and subcommand answers --help cleanly.

Catches regressions in:
- module-level imports (e.g. removed constants still imported elsewhere)
- @click.option decorator typos that fail at registration time
- broken `default=callable()` evaluations executed when --help builds the usage line

Does NOT catch:
- lazy imports inside command bodies
- runtime option validation
- callables that only fire on actual invocation

Phase-specific dry-run tests cover those (see test_incusos_provider_journal.py
etc.) by invoking the high-risk commands with mocked externals.
"""

from __future__ import annotations

import click
import pytest
from click.testing import CliRunner

# Import the assembled CLI; this triggers every cli.add_command(...) call in
# sddc.cli, which is itself the broadest available registration smoke check.
import sddc.cli  # noqa: F401
from sddc.cli import cli


def _walk(group: click.Group, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Yield argv paths for every group and leaf command reachable from `group`.

    Returns paths like ('incusos',) and ('incusos', 'set-offline') so we can
    invoke `sddc incusos --help` and `sddc incusos set-offline --help`.
    """
    paths: list[tuple[str, ...]] = []
    for name, cmd in group.commands.items():
        path = prefix + (name,)
        paths.append(path)
        if isinstance(cmd, click.Group):
            paths.extend(_walk(cmd, path))
    return paths


ALL_PATHS = _walk(cli)
# Sanity-check: the CLI we ship registers a non-trivial number of commands.
# If a refactor accidentally drops the bulk of them we want to know.
assert len(ALL_PATHS) >= 50, f"expected >=50 sddc commands registered, got {len(ALL_PATHS)}"


def test_root_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output


@pytest.mark.parametrize(
    "argv",
    ALL_PATHS,
    ids=lambda p: " ".join(p),
)
def test_command_help(argv: tuple[str, ...]) -> None:
    """Every registered command/subcommand must produce --help cleanly."""
    runner = CliRunner()
    result = runner.invoke(cli, [*argv, "--help"])
    if result.exit_code != 0:
        # Make the failure self-contained - show what we tried and what blew up.
        msg = (
            f"`sddc {' '.join(argv)} --help` exited {result.exit_code}\n"
            f"--- stdout/stderr ---\n{result.output}\n"
            f"--- exception ---\n{result.exception!r}\n"
        )
        if result.exception is not None:
            import traceback

            tb = "".join(traceback.format_exception(result.exception))
            msg += f"--- traceback ---\n{tb}"
        raise AssertionError(msg)
