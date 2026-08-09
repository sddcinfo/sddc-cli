"""The ``aidp`` Click command group.

Isolated so command submodules attach to it without importing the package
``__init__`` (which would create a circular import).
"""

import click


@click.group()
def aidp() -> None:
    """AI Data Platform lifecycle on the x86 production box (amd-gaming)."""
