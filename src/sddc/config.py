"""Configuration loading for sddc - nodes.json, credentials, and cluster config."""

import base64
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


class ConfigError(Exception):
    """Raised when configuration files cannot be loaded or parsed."""


# Default config directory: sddc-cli/config/
_PACKAGE_DIR = Path(__file__).parent
_PROJECT_DIR = _PACKAGE_DIR.parent.parent
DEFAULT_CONFIG_DIR = _PROJECT_DIR / "config"

CREDENTIALS_FILE = os.path.expanduser("~/.redfish_credentials")


@dataclass
class Node:
    hostname: str  # "console-node1"
    console_ip: str  # BMC IP (10.10.1.11)
    console_mac: str = ""
    os_ip: str = ""  # OS IP (10.10.1.21)
    os_mac: str = ""
    os_hostname: str = ""  # "node1"
    storage_ip: str = ""  # Storage IP (10.10.2.21)
    storage_mac: str = ""  # Storage NIC MAC
    boot_disk: str = ""  # Boot disk device (sda)
    boot_disk_id: str = ""  # Boot disk wwn-* ID for IncusOS installer
    ceph_ip: str = ""  # Legacy backward compat

    def to_dict(self):
        return asdict(self)


def load_nodes(config_dir: str | None = None) -> list[Node]:
    """Load all nodes from nodes.json."""
    path = Path(config_dir or DEFAULT_CONFIG_DIR) / "nodes.json"
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"nodes file not found at {path}")
    except json.JSONDecodeError:
        raise ConfigError(f"could not decode JSON from {path}")

    nodes = []
    for entry in data.get("nodes", []):
        nodes.append(
            Node(
                hostname=entry.get("hostname", ""),
                console_ip=entry.get("console_ip", ""),
                console_mac=entry.get("console_mac", ""),
                os_ip=entry.get("os_ip", ""),
                os_mac=entry.get("os_mac", ""),
                os_hostname=entry.get("os_hostname", ""),
                storage_ip=entry.get("storage_ip", ""),
                storage_mac=entry.get("storage_mac", ""),
                boot_disk=entry.get("boot_disk", ""),
                boot_disk_id=entry.get("boot_disk_id", ""),
                ceph_ip=entry.get("ceph_ip", entry.get("storage_ip", "")),
            )
        )
    return nodes


def load_credentials(credentials_file: str | None = None) -> tuple:
    """Load BMC credentials.

    Returns (username, password) tuple.

    Priority:
    1. Age-encrypted store / env vars (REDFISH_USERNAME + REDFISH_PASSWORD)
    2. Legacy ~/.redfish_credentials file
    """
    from sddc.creds import get_credential

    username = get_credential("REDFISH_USERNAME")
    password = get_credential("REDFISH_PASSWORD")
    if username and password:
        return username, password

    # Legacy fallback
    path = credentials_file or CREDENTIALS_FILE
    try:
        with open(path) as f:
            content = f.read().strip()
    except FileNotFoundError:
        raise ConfigError(f"BMC credentials not found. Set with 'sddc creds set' or create {path}")

    if content.startswith("REDFISH_AUTH="):
        auth_str = content.split("=", 1)[1].strip('"')
        parts = auth_str.split(":", 1)
        if len(parts) == 2:
            return parts[0], parts[1]

    raise ConfigError(f"could not parse REDFISH_AUTH in {path}")


def resolve_nodes(
    identifiers: list[str],
    all_nodes: list[Node],
) -> list[Node]:
    """Resolve node identifiers to Node objects.

    Matches on hostname, os_hostname, or raw IP (console_ip).
    """
    matched = []
    for ident in identifiers:
        ident = ident.strip()
        found = False
        for node in all_nodes:
            if ident in (node.hostname, node.os_hostname, node.console_ip):
                matched.append(node)
                found = True
                break
        if not found:
            # Treat as raw IP - create a minimal Node
            matched.append(Node(hostname=ident, console_ip=ident))
    return matched


def load_truenas_config(config_dir: str | None = None) -> dict:
    """Load TrueNAS config from truenas.json."""
    path = Path(config_dir or DEFAULT_CONFIG_DIR) / "truenas.json"
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"TrueNAS config not found at {path}")
    except json.JSONDecodeError:
        raise ConfigError(f"could not decode JSON from {path}")


def _load_cluster_file(config_dir: str | None = None) -> dict:
    """Read and parse the raw cluster-config.json document."""
    path = Path(config_dir or DEFAULT_CONFIG_DIR) / "cluster-config.json"
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"cluster config not found at {path}")
    except json.JSONDecodeError:
        raise ConfigError(f"could not decode JSON from {path}")


def list_clusters(config_dir: str | None = None) -> list[str]:
    """Return the names of all defined clusters."""
    data = _load_cluster_file(config_dir)
    return sorted((data.get("clusters") or {}).keys())


def get_default_cluster(config_dir: str | None = None) -> str:
    """Return the configured default cluster name."""
    data = _load_cluster_file(config_dir)
    name = data.get("default_cluster")
    if not name:
        raise ConfigError("cluster-config.json has no 'default_cluster'")
    return name


def load_cluster_config(config_dir: str | None = None, cluster: str | None = None) -> dict:
    """Load one cluster's config from cluster-config.json.

    The file uses a nested schema::

        {"default_cluster": "lab-current",
         "clusters": {"lab-current": {...}, "dap-staging": {...}}}

    Returns the selected cluster's sub-document (the same flat shape every
    consumer already expects). With no ``cluster`` arg the configured
    ``default_cluster`` is returned, so existing single-cluster callers
    keep working unchanged while new code can target a named cluster.
    """
    data = _load_cluster_file(config_dir)
    clusters = data.get("clusters")
    if not isinstance(clusters, dict) or not clusters:
        raise ConfigError("cluster-config.json must use the nested {'default_cluster', 'clusters': {...}} schema")
    name = cluster or data.get("default_cluster")
    if not name:
        raise ConfigError("no cluster specified and 'default_cluster' is unset in cluster-config.json")
    if name not in clusters:
        raise ConfigError(f"unknown cluster {name!r}; defined: {sorted(clusters)}")
    return clusters[name]


def dap_host_records(config: dict) -> dict[str, str]:
    """DAP hostname -> IP records derived from a cluster's metallb block.

    Single source of truth for every place these lab-local *.sddc.info
    names must resolve: the runner's /etc/hosts pin, mgmt's dnsmasq, and
    the Talos nodes' machine.network.extraHostEntries. Returns ``{}``
    unless the cluster's metallb block defines the DAP service IPs - so
    lab-current (no registry_ip/istio_ingress_ip/portal_ip) is naturally
    untouched and only dap-staging gets entries.
    """
    mlb = config.get("metallb", {}) or {}
    domain = (config.get("cluster", {}) or {}).get("domain", "sddc.info")
    rec: dict[str, str] = {}
    if mlb.get("registry_ip"):
        rec[f"registry.{domain}"] = mlb["registry_ip"]
    # dap-* records are only emitted on clusters that ACTUALLY host
    # DAP. The portal_ip is our DAP-presence sentinel (it's only set
    # in the dap-staging metallb block; lab-current has none).
    if not mlb.get("portal_ip"):
        return rec
    # dap-orchestrator goes to ingress-nginx, NOT Istio. The NEO chart
    # ships only a `nginx`-class Ingress (no Istio Gateway / VirtualService),
    # so istio_ingress_ip has no listener for that host and the user gets
    # a TCP RST. (Discovered the hard way: 2026-05-18 install hit
    # "Connection refused on 10.10.1.81:443" - the cluster's istio LB IP.)
    # mtls-* variants still go through Istio so SPIRE-fronted mTLS terminates
    # there.
    nginx = mlb.get("nginx_ingress_ip") or mlb.get("ingress_ip")
    if nginx:
        rec[f"dap-orchestrator.{domain}"] = nginx
    if mlb.get("istio_ingress_ip"):
        ii = mlb["istio_ingress_ip"]
        rec[f"mtls-dap-orchestrator.{domain}"] = ii
        rec[f"mtls-recovery-dap-orchestrator.{domain}"] = ii
    rec[f"dap-portal.{domain}"] = mlb["portal_ip"]
    return rec


def dap_registry_ca_b64(cluster: str | None) -> str | None:
    """base64(PEM) of a cluster's DAP registry CA, or None.

    The runner trusts this CA via ``update-ca-certificates``; the Talos
    NODES need it in ``machine.registries.config`` so containerd can
    verify ``registry.sddc.info`` when pulling NEO/portal images. Path
    mirrors the runner CA push (``~/.sddc/dap/<cluster>-ca.crt``).
    Returns None for lab-current / any cluster with no CA file, so the
    live cluster is naturally left untouched.
    """
    if not cluster:
        return None
    ca = Path.home() / ".sddc" / "dap" / f"{cluster}-ca.crt"
    if not ca.is_file():
        return None
    return base64.b64encode(ca.read_bytes()).decode("ascii")
