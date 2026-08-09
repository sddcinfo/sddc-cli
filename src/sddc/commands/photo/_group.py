"""The ``photo`` Click command group: a thin front over the photo-forge engine.

Isolated in its own module so the subcommand modules can attach to the group
without importing the package ``__init__`` (avoids a circular import)."""

from __future__ import annotations

import click


@click.group()
def photo() -> None:
    """Run the photo-forge still-photo pipeline against a project.

    photo-forge is a separate private engine repo (resolved from
    ``PHOTO_FORGE_DIR``, else ``<state>/repos/photo-forge``); each photo project
    is its own data repo (``--project``, else ``PHOTO_PROJECT_DIR``). The verbs
    pass through to the engine entry points; ``bakeoff`` and ``run`` additionally
    drive the imagegen GPU mode: they bring the photo image flavor up, point the
    engine at the live SwarmUI ClusterIP, and (``run``) restore the box after.
    """
