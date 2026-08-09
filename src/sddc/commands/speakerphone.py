"""sddc speakerphone - thin shim around ``meeting-scribe speakerphone``.

The full implementation lives in
``repos/meeting-scribe/src/meeting_scribe/cli/speakerphone.py`` because
the daemon talks to meeting-scribe's UDS namespace and shares the same
mapping/settings store. This shim exists so ``sddc *`` users can reach
the speakerphone surface without context-switching to the
``meeting-scribe`` CLI.

Install both packages in the same venv (the standard sddcinfo bootstrap
does this already):

    pip install -e ./sddc-cli ./repos/meeting-scribe

Then ``sddc speakerphone <subcommand>`` and ``meeting-scribe
speakerphone <subcommand>`` are the same surface.
"""

from __future__ import annotations

import click

try:
    # The meeting-scribe CLI registers the ``speakerphone`` group on
    # its root ``cli`` via decorator side effects when the module is
    # imported. Reaching in for the group object lets us re-export it
    # without duplicating any of the subcommand bodies.
    from meeting_scribe.cli import cli as _meeting_scribe_cli  # type: ignore[import-not-found]  # noqa: F401
    from meeting_scribe.cli.speakerphone import (  # type: ignore[import-not-found]
        speakerphone_group as _meeting_scribe_speakerphone,
    )
except ImportError:
    _meeting_scribe_speakerphone = None


if _meeting_scribe_speakerphone is not None:
    speakerphone = _meeting_scribe_speakerphone
else:

    @click.group()
    def speakerphone() -> None:
        """meeting-scribe is not installed in this venv.

        Install it from the sibling repo:
            pip install -e ~/sddcinfo/repos/meeting-scribe

        Or call directly:  meeting-scribe speakerphone --help
        """
        click.echo(
            "meeting-scribe is not installed in this venv.\n"
            "  pip install -e ~/sddcinfo/repos/meeting-scribe\n"
            "  # then re-run `sddc speakerphone --help`",
            err=True,
        )
        raise click.exceptions.Exit(1)
