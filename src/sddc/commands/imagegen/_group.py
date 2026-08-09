"""The ``imagegen`` Click command group.

Isolated in its own module so the subcommand modules (up/down/status/models)
can attach to the group without importing the package ``__init__`` (which would
create a circular import)."""

from __future__ import annotations

import click


@click.group()
def imagegen() -> None:
    """SwarmUI/ComfyUI image-generation pipeline (GPU-exclusive mode).

    `up` vacates the GPU (scales meeting-scribe + the coding vLLM to 0 via the
    autosre latch) and brings SwarmUI up; `down` reverses it. `up` is an
    idempotent reconciler: it no-ops when already healthy and repairs a
    crash-interrupted limbo state. SwarmUI is ClusterIP-only - reach it via an
    SSH tunnel / `kubectl port-forward` (it ships a noauth admin surface).
    """
