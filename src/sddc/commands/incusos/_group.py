"""The ``incusos`` Click command group.

Isolated in its own module so command/helper submodules can attach
commands to the group without importing the package ``__init__`` (which
would create a circular import).
"""

import click


@click.group()
def incusos():
    """Incus OS management commands."""
    pass
