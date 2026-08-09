"""Kubernetes command group + Click-context helpers.

The ``@click.group()`` object lives here (and only here) so command
submodules can ``from ._group import k8s`` and register with
``@k8s.command(...)`` without a circular import back through the
package ``__init__``.
"""

from pathlib import Path

import click

from sddc.config import ConfigError, get_default_cluster
from sddc.tools.talosctl import cluster_kubeconfig

# Data directory containing shipped manifests
DATA_DIR = Path(__file__).parent.parent.parent / "data" / "k8s"


def _get_config_dir(ctx):
    """Get config dir from Click context."""
    return ctx.obj.config_dir if hasattr(ctx.obj, "config_dir") else None


def _get_cluster(ctx):
    """Selected cluster name from Click context (None → config default)."""
    return getattr(ctx.obj, "cluster", None)


def _cluster_arg(ctx):
    """Non-default cluster name, or None for the default cluster."""
    sel = _get_cluster(ctx)
    if not sel:
        return None
    try:
        if sel == get_default_cluster(_get_config_dir(ctx)):
            return None
    except ConfigError:
        pass
    return sel


def _kc(ctx):
    """Per-cluster kubeconfig path, or None for the default/live cluster.

    None preserves the exact ambient-kubeconfig behavior for every
    existing deploy command; a non-default cluster gets its isolated
    ~/.kube/<cluster>.kubeconfig so deploys never hit the live cluster.
    """
    cl = _cluster_arg(ctx)
    return str(cluster_kubeconfig(cl)) if cl else None


@click.group()
@click.option(
    "--cluster",
    default=None,
    help="Target cluster in cluster-config.json (default: configured default_cluster).",
)
@click.pass_context
def k8s(ctx, cluster):
    """Kubernetes application stack commands."""
    if cluster is not None:
        ctx.obj.cluster = cluster
