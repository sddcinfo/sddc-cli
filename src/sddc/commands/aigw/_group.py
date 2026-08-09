"""The ``aigw`` Click command group.

Isolated in its own module so the subcommand modules (up/down/status) can attach
to the group without importing the package ``__init__`` (which would create a
circular import)."""

from __future__ import annotations

import click


@click.group()
def aigw() -> None:
    """AI gateway: LiteLLM proxy in front of the coding vLLM engine.

    Sits between external connectors and the vLLM engine so every request is
    captured and shipped to Langfuse. vLLM stays ClusterIP-only, so connectors
    cannot bypass the gateway; only the gateway is published on the LAN
    (host :8010). Operator-only: NOT part of the customer install path.

    `up` deploys/reconciles the gateway; `down` removes it; `status` shows the
    LAN endpoint, pod health, and the Langfuse target.
    """
