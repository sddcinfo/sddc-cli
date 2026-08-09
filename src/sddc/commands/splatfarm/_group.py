"""The ``splatfarm`` Click command group.

Isolated so command submodules attach to it without importing the package
``__init__`` (which would create a circular import).
"""

import click


@click.group()
def splatfarm() -> None:
    """Self-contained k3s-pod splat pipeline (GB10 / amd-gaming / cloud)."""
