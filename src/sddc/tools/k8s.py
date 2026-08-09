"""K8s manifest rendering primitives.

Stable tool-layer surface for sddc.commands.k8s and blueprint plugins
under sddc.blueprint.plugins.k8s_*.
"""

import json
from pathlib import Path


def render_manifest(path: Path, config: dict, nodes: list | None = None) -> str:
    """Render a k8s manifest template by substituting config values.

    Replaces hardcoded IPs, domains, and other config-driven values
    using simple string replacement. Returns the rendered text.
    """
    text = Path(path).read_text()

    domain = config.get("cluster", {}).get("domain", "sddc.info")
    metallb = config.get("metallb", {})
    linstor = config.get("linstor", {})
    k8s_cfg = config.get("kubernetes", {})

    replacements = {
        # MetalLB IP pool range
        "10.10.1.50-10.10.1.79": (f"{metallb.get('pool_start', '10.10.1.50')}-{metallb.get('pool_end', '10.10.1.79')}"),
        # MetalLB service IPs (in annotation values)
        'loadBalancerIPs: "10.10.1.50"': f'loadBalancerIPs: "{metallb.get("grafana_ip", "10.10.1.50")}"',
        'loadBalancerIPs: "10.10.1.51"': f'loadBalancerIPs: "{metallb.get("alertmanager_ip", "10.10.1.51")}"',
        'loadBalancerIPs: "10.10.1.60"': f'loadBalancerIPs: "{metallb.get("ingress_ip", "10.10.1.60")}"',
        # Domain names
        "grafana.apps.sddc.info": f"grafana.apps.{domain}",
        "argocd.apps.sddc.info": f"argocd.apps.{domain}",
        "prometheus.apps.sddc.info": f"prometheus.apps.{domain}",
        "alertmanager.apps.sddc.info": f"alertmanager.apps.{domain}",
        # Cluster name (appears unquoted in YAML: `cluster: sddc-k8s`)
        "cluster: sddc-k8s": f"cluster: {k8s_cfg.get('cluster_name', 'sddc-k8s')}",
        # Linstor controller
        "http://10.10.1.122:3370": (
            f"http://{linstor.get('controller_ip', '10.10.1.122')}:{linstor.get('controller_port', 3370)}"
        ),
    }

    for old, new in replacements.items():
        text = text.replace(old, new)

    # --- Data-driven observability tokens -----------------------------
    # Purely additive: these __TOKEN__ placeholders appear ONLY in the
    # new monitoring manifests, so existing manifests render byte-for-
    # byte unchanged (config.get(...) defaults keep configs lacking the
    # bmc/observability blocks safe). Command-computed/secret values
    # (grafana.enabled, mTLS PEMs) are injected by the command, never
    # here - render stays config-only.
    obs = config.get("observability", {}) or {}
    probes = obs.get("probes", {}) or {}
    remote = obs.get("remote_prom", {}) or {}
    bmc_hosts = (config.get("bmc", {}) or {}).get("hosts", []) or []
    mikrotik_host = (config.get("mikrotik", {}) or {}).get("host", "10.10.1.3")
    bmc_ips = [h.get("ip", "") for h in bmc_hosts if h.get("ip")]
    token_repl = {
        "__CLUSTER_NAME__": k8s_cfg.get("cluster_name", "sddc-k8s"),
        "__LINSTOR_PLACEMENT_COUNT__": str(linstor.get("replica_count", 2)),
        "__GRAFANA_LB_IP__": metallb.get("grafana_ip", "10.10.1.50"),
        "__ALERTMANAGER_LB_IP__": metallb.get("alertmanager_ip", "10.10.1.51"),
        "__LINSTOR_SCRAPE_TARGET__": (
            f"{linstor.get('controller_ip', '10.10.1.122')}:{linstor.get('controller_port', 3370)}"
        ),
        "__REMOTE_PROM_HOST__": remote.get("host", ""),
        "__REMOTE_PROM_ALLOW_RANGES__": ",".join(remote.get("allow_source_ranges", []) or []),
        "__BMC_NODES_JSON__": json.dumps(
            [{"hostname": h.get("hostname", ""), "ip": h.get("ip", "")} for h in bmc_hosts]
        ),
        "__BLACKBOX_HTTPS_TARGETS__": json.dumps(probes.get("https", []) or []),
        "__BLACKBOX_DNS_TARGETS__": json.dumps(probes.get("dns", []) or []),
        "__BLACKBOX_ICMP_TARGETS__": json.dumps(probes.get("icmp", []) or []),
        "__MIKROTIK_HOST__": mikrotik_host,
        "__BMC_IP_TARGETS__": json.dumps(bmc_ips),
    }
    for old, new in token_repl.items():
        text = text.replace(old, str(new))

    # Replace node IPs in scrape targets and config maps
    if nodes:
        for i, node in enumerate(nodes):
            # Prometheus node-exporter scrape targets (10.10.1.21:9100 etc.)
            old_ip = f"10.10.1.{21 + i}"
            text = text.replace(f"'{old_ip}:9100'", f"'{node.os_ip}:9100'")
            # Redfish exporter BMC IPs
            text = text.replace(f'"10.10.1.{11 + i}"', f'"{node.console_ip}"')

    return text
