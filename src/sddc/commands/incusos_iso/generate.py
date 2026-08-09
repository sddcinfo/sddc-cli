"""IncusOS `generate-iso` command: per-node ISO with baked-in seed."""

import os

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.seed import SEED_OFFSET, build_seed_tar, inject_seed

from ._core import _base_image, _image_dir

# ---------------------------------------------------------------------------
# generate-iso command (unchanged)
# ---------------------------------------------------------------------------


@click.command(name="generate-iso")
@click.option("--base-image", default=None, help="Path to base IncusOS ISO.")
@click.option("--output-dir", default=None, help="Directory for generated ISOs.")
@click.option(
    "--provider-url",
    default="http://10.10.1.1/incusos-mirror/os",
    help=(
        "HTTP base URL of the local IncusOS mirror - gets baked into the seed "
        "as `provider.yaml` so first-boot fetches apps over plain HTTP from "
        "the mgmt host (no DNS redirect / TLS / CA injection). Pass "
        "empty string to skip and fall back to the public CDN."
    ),
)
@pass_context
def generate_iso(nctx, base_image, output_dir, provider_url):
    """Generate per-node IncusOS ISOs with baked-in seed config.

    \b
    Creates an ISO for each targeted node by injecting a seed tar
    (install.yaml, applications.yaml, incus.yaml, network.yaml, update.yaml,
    plus provider.yaml when --provider-url is set) into the base IncusOS
    ISO at the expected offset.

    \b
    Prerequisites:
      - Base ISO at --base-image path
      - boot_disk_id set in nodes.json (run 'sddc incusos discover-disks' first)
      - Incus client cert at ~/.config/incus/client.crt
      - Local mirror populated for the base ISO version
        (run 'sddc incusos mirror-apps' first)
    """
    if base_image is None:
        base_image = _base_image()
    if output_dir is None:
        output_dir = _image_dir()

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    if not os.path.exists(base_image):
        raise SddcError(f"Base image not found: {base_image}", json_mode=nctx.json_mode)

    os.makedirs(output_dir, exist_ok=True)

    # The cluster leader is the first node in nodes.json (matches what
    # `sddc cluster init` uses). Generated ISOs differ: leader gets the
    # default Incus configuration baked in (apply_defaults=true + the
    # mgmt-admin trust cert), joiners get a stripped seed with
    # apply_defaults=false so the cluster's `join` API can distribute
    # networks + storage pools + trust certs without colliding with
    # node-local defaults. Per IncusOS tutorial doc/tutorials/incus-cluster.md.
    from sddc.config import load_nodes

    try:
        all_cluster_nodes = load_nodes(nctx.config_dir)
        leader_hostname = all_cluster_nodes[0].os_hostname if all_cluster_nodes else None
    except Exception:
        leader_hostname = None
    if leader_hostname is None:
        # Fallback: first targeted node. Less correct (a partial run
        # might mis-identify the leader) but better than crashing.
        leader_hostname = nctx.nodes[0].os_hostname

    results = []
    for node in nctx.nodes:
        if not node.os_hostname:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_hostname configured",
                }
            )
            continue

        is_leader = node.os_hostname == leader_hostname

        try:
            url = provider_url or None
            role = "leader" if is_leader else "joiner"
            if url:
                click.echo(f"[{node.os_hostname}] Building seed tar ({role}, provider=images, server_url={url})...")
            else:
                click.echo(f"[{node.os_hostname}] Building seed tar ({role}, no provider override - public CDN)...")
            seed_data = build_seed_tar(node, provider_url=url, is_cluster_leader=is_leader)

            click.echo(
                f"[{node.os_hostname}] Injecting seed into ISO ({len(seed_data)} bytes at offset {SEED_OFFSET})..."
            )
            output_path = inject_seed(base_image, seed_data, output_dir, node)

            iso_size = os.path.getsize(output_path)
            click.echo(f"[{node.os_hostname}] Generated: {output_path} ({iso_size / (1024**3):.2f} GB)")

            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"ISO generated for {node.os_hostname}",
                        "iso_path": output_path,
                        "seed_size": len(seed_data),
                        "iso_size": iso_size,
                    },
                }
            )
        except Exception as e:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": str(e),
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
