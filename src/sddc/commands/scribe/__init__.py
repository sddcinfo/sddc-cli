"""`sddc scribe`: meeting-scribe host-side control on a linux-server (amd-gaming).

The GB10 switches GPU tenants with `sddc k3s mode` (autosre latch, unified-memory
drain). A linux-server has no autosre latch: its GPU arbitration is the box flock
broker (shared with aidp), so scribe gets its own transactional mode command that
holds the SAME lock file as aidp under its own unit, drain-fences on acquire, and
records/restores the pre-transition tenant state so a failed switch never strands
the box.
"""

from __future__ import annotations

import click

from sddc.commands.scribe.mode import mode


@click.group()
def scribe() -> None:
    """meeting-scribe host control (linux-server GPU mode)."""


scribe.add_command(mode)
