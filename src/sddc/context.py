"""Shared Click context + multi-node runner helpers.

Lifted out of ``sddc.cli`` so the concrete command modules (which
register themselves into ``cli`` via ``add_command`` at the bottom of
``cli.py``) can import ``pass_context`` / ``run_on_nodes`` /
``run_on_nodes_ssh`` without creating a circular import (commands →
cli.py → commands).

``sddc.cli`` re-exports every name declared here for backward
compatibility; anything already importing from ``sddc.cli`` keeps
working, but new code should import from ``sddc.context`` directly.
"""

from __future__ import annotations

import concurrent.futures

import click

from sddc.config import ConfigError, load_cluster_config, load_credentials, load_nodes, resolve_nodes
from sddc.output import SddcError, print_multi_node_results
from sddc.tools.redfish import RedfishClient, RedfishError


class NodeContext:
    """Holds resolved nodes, credentials, and global flags for BMC commands."""

    def __init__(self):
        self._nodes = None
        self._username = None
        self._password = None
        self.json_mode = False
        self.verbose = False
        self.config_dir = None
        # Selected cluster name (set by the `talos`/`k8s` --cluster group
        # option); None means "use cluster-config.json default_cluster".
        self.cluster = None
        # Raw selectors stored by cli(), resolved lazily
        self._node_names = ()
        self._node_csv = None
        self._all_nodes = False

    @property
    def username(self):
        if self._username is None:
            self._load_credentials()
        return self._username

    @username.setter
    def username(self, value):
        self._username = value

    @property
    def password(self):
        if self._password is None:
            self._load_credentials()
        return self._password

    @password.setter
    def password(self, value):
        self._password = value

    @property
    def nodes(self):
        if self._nodes is None:
            self._resolve_nodes()
        return self._nodes

    @nodes.setter
    def nodes(self, value):
        self._nodes = value

    def _load_credentials(self):
        """Load BMC credentials on first access."""
        try:
            self._username, self._password = load_credentials()
        except ConfigError:
            self._username = ""
            self._password = ""
            raise

    def _resolve_nodes(self):
        """Resolve node selectors on first access."""
        try:
            all_available = load_nodes(self.config_dir)
        except ConfigError:
            self._nodes = []
            raise

        if self._all_nodes:
            self._nodes = all_available
        elif self._node_csv:
            identifiers = [n.strip() for n in self._node_csv.split(",")]
            self._nodes = resolve_nodes(identifiers, all_available)
        elif self._node_names:
            self._nodes = resolve_nodes(list(self._node_names), all_available)
        else:
            self._nodes = []

    def get_client(self, node):
        """Create a Redfish client for a given node's BMC."""
        return RedfishClient(
            node.console_ip,
            self.username,
            self.password,
        )


class ClusterContext:
    """Holds cluster-wide configuration for infrastructure commands."""

    def __init__(self, config_dir=None):
        self._config = None
        self._nodes = None
        self.config_dir = config_dir

    @property
    def config(self):
        if self._config is None:
            self._config = load_cluster_config(self.config_dir)
        return self._config

    @property
    def nodes(self):
        if self._nodes is None:
            self._nodes = load_nodes(self.config_dir)
        return self._nodes


class SddcContext:
    """Unified context -- lazily provides both node and cluster contexts."""

    def __init__(self):
        self.node_ctx = None
        self.cluster_ctx = None
        self.json_mode = False
        self.verbose = False
        self.config_dir = None


pass_node_context = click.make_pass_decorator(NodeContext, ensure=True)
pass_sddc_context = click.make_pass_decorator(SddcContext, ensure=True)

# Backward-compatible alias used by all BMC commands
pass_context = pass_node_context


def run_on_nodes(nctx, operation, label=None):
    """Run an operation on all targeted nodes, collecting results.

    When multiple nodes are targeted, operations run in parallel using
    a thread pool.  Single-node calls use the serial fast path.

    Args:
        nctx: NodeContext with nodes, credentials, flags
        operation: callable(client, node) -> dict (the result data)
        label: optional label for the operation (used in verbose mode)

    Returns:
        list of result dicts, one per node (original node order)
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    # Force eager credential loading before spawning threads
    _ = nctx.username

    nodes = nctx.nodes

    def _run_one(node):
        if nctx.verbose and not nctx.json_mode:
            action_label = label or "operation"
            click.echo(f"[{node.hostname}] Running {action_label}...")
        try:
            client = nctx.get_client(node)
            data = operation(client, node)
            return {"node": node.hostname, "success": True, "data": data}
        except RedfishError as e:
            return {"node": node.hostname, "success": False, "error": str(e)}
        except Exception as e:
            return {"node": node.hostname, "success": False, "error": f"Unexpected error: {e}"}

    if len(nodes) == 1:
        results = [_run_one(nodes[0])]
    else:
        # Map futures back to the original index so that ordering stays deterministic.
        result_by_index = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            future_to_idx = {pool.submit(_run_one, node): idx for idx, node in enumerate(nodes)}
            for future in concurrent.futures.as_completed(future_to_idx):
                idx = future_to_idx[future]
                result_by_index[idx] = future.result()
        results = [result_by_index[i] for i in range(len(nodes))]

    any_failed = any(not r["success"] for r in results)

    # Output
    print_multi_node_results(results, json_mode=nctx.json_mode)

    if any_failed:
        raise click.exceptions.Exit(1)

    return results


def run_on_nodes_ssh(nctx, operation, label=None):
    """Run an SSH operation on all targeted nodes, collecting results.

    Like run_on_nodes() but for rescue/SSH commands where the operation
    builds its own result dict.  No RedfishClient is created.

    When multiple nodes are targeted, operations run in parallel using
    a thread pool.  Single-node calls use the serial fast path.

    Args:
        nctx: NodeContext with nodes and flags
        operation: callable(node) -> dict with node/success/data|error keys
        label: optional label for the operation (used in verbose mode)

    Returns:
        list of result dicts, one per node (original node order)
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    nodes = nctx.nodes

    if len(nodes) == 1:
        results = [operation(nodes[0])]
    else:
        result_by_index = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            future_to_idx = {pool.submit(operation, node): idx for idx, node in enumerate(nodes)}
            for future in concurrent.futures.as_completed(future_to_idx):
                idx = future_to_idx[future]
                result_by_index[idx] = future.result()
        results = [result_by_index[i] for i in range(len(nodes))]

    any_failed = any(not r["success"] for r in results)

    print_multi_node_results(results, json_mode=nctx.json_mode)

    if any_failed:
        raise click.exceptions.Exit(1)

    return results
