"""The ``dapo`` Click command group + nested ``runner`` subgroup.

Isolated in its own module so the phase command submodules can attach
commands to the group(s) without importing the package ``__init__``
(which would create a circular import). The ``runner`` subgroup is
attached to ``dapo`` here so it stays nested regardless of which module
registers its subcommands.
"""

from __future__ import annotations

import click


@click.group()
def dapo() -> None:
    """On-prem Dell Automation Platform (NEO) deployment."""


@dapo.group()
def runner() -> None:
    """Manage the amd64 dap-runner Incus VM (install host)."""
