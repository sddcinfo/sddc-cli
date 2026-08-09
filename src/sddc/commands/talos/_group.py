"""Talos Linux command group + Click-context helpers.

The `@click.group()` object lives here (and only here) so command
submodules can ``from ._group import talos`` and register with
``@talos.command(...)`` without a circular import back through the
package ``__init__``.
"""

import click

from sddc.config import ConfigError, get_default_cluster

IMAGE_ALIAS = "talos/latest"
BOOT_TIMEOUT = 300


def _get_config_dir(ctx):
    """Get config dir from Click context."""
    return ctx.obj.config_dir if hasattr(ctx.obj, "config_dir") else None


def _get_cluster(ctx):
    """Selected cluster name from Click context (None → config default)."""
    return getattr(ctx.obj, "cluster", None)


def _cluster_arg(ctx):
    """Non-default cluster name, or None for the default cluster.

    None keeps the legacy single-cluster build/secrets/kubeconfig paths
    so the live (default) cluster's tooling is never relocated; any other
    cluster gets fully isolated per-cluster paths.
    """
    sel = _get_cluster(ctx)
    if not sel:
        return None
    try:
        if sel == get_default_cluster(_get_config_dir(ctx)):
            return None
    except ConfigError:
        pass
    return sel


def _image_alias(cluster: str | None) -> str:
    """Incus image alias for a cluster.

    The default cluster keeps the legacy ``talos/latest`` alias; a
    non-default cluster gets its own ``talos/<cluster>`` so importing a
    different pinned Talos version never collides with (or is silently
    skipped because of) the live cluster's image on the shared Incus.
    """
    return IMAGE_ALIAS if not cluster else f"talos/{cluster}"


@click.group()
@click.option(
    "--cluster",
    default=None,
    help="Target cluster in cluster-config.json (default: configured default_cluster).",
)
@click.pass_context
def talos(ctx, cluster):
    """Talos Linux VM management commands."""
    if cluster is not None:
        ctx.obj.cluster = cluster
