"""`sddc monitoring` Click group + context helpers.

The cluster-scoping helpers (`_kc`, `_cluster_arg`, …) and the shipped
manifest `DATA_DIR` are *reused* from the k8s command package rather
than duplicated - full-stack observability deploys to the same clusters
with the same kubeconfig-isolation contract.
"""

from __future__ import annotations

import click

# Reuse - do not duplicate - the proven k8s cluster-scoping helpers.
from sddc.commands.k8s._group import (  # noqa: F401
    DATA_DIR,
    _cluster_arg,
    _get_cluster,
    _get_config_dir,
    _kc,
)


@click.group()
@click.option(
    "--cluster",
    default=None,
    help="Target cluster in cluster-config.json (default: configured default_cluster).",
)
@click.pass_context
def monitoring(ctx, cluster):
    """Full-stack observability: Prometheus/Grafana/Alertmanager + exporters."""
    if cluster is not None:
        ctx.obj.cluster = cluster
