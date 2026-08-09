"""sddc ppt - thin shim that re-exports the standalone ppt-craft CLI.

The full implementation lives in `repos/ppt-craft/` (separate git repo,
mirrors the meeting-scribe layout). Install ppt-craft alongside sddc-cli
in the same venv:

    pip install -e ./sddc-cli ./repos/ppt-craft

Then `sddc ppt <subcommand>` and `ppt-craft <subcommand>` are the same
surface - pick whichever is more convenient.
"""

from __future__ import annotations

import click

try:
    from ppt_craft.cli import cli as _ppt_craft_cli  # type: ignore[import-not-found]
except ImportError:
    _ppt_craft_cli = None


if _ppt_craft_cli is not None:
    ppt = _ppt_craft_cli
else:

    @click.group()
    def ppt() -> None:
        """ppt-craft is not installed.

        Install it from sibling repo:
            pip install -e ~/sddcinfo/repos/ppt-craft

        Or run the standalone CLI: `ppt-craft --help`
        """
        click.echo(
            "ppt-craft is not installed in this venv.\n"
            "  pip install -e ~/sddcinfo/repos/ppt-craft\n"
            "  # then re-run `sddc ppt --help`",
            err=True,
        )
        raise click.exceptions.Exit(1)
