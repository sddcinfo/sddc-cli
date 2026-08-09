"""The ``k3s`` Click command group.

Isolated in its own module so command/helper submodules can attach
commands to the group without importing the package ``__init__`` (which
would create a circular import).
"""

import click


@click.group()
def k3s() -> None:
    """k3s single-node cluster for meeting-scribe production deployment."""
