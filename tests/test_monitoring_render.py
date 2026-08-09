"""Render-layer tests for the monitoring manifests.

Asserts data-driven token substitution and that dap-staging renders
with no lab-current literals and Grafana disabled.
"""

from pathlib import Path

from sddc.commands.k8s import _render_manifest

DATA_DIR = Path(__file__).parent.parent / "src" / "sddc" / "data" / "k8s"

DAP_CONFIG = {
    "cluster": {"domain": "sddc.info"},
    "metallb": {"grafana_ip": "10.10.1.86", "alertmanager_ip": "10.10.1.87"},
    "linstor": {"controller_ip": "10.10.1.122", "controller_port": 3370},
    "kubernetes": {"cluster_name": "sddc-dap-k8s"},
    "mikrotik": {"host": "10.10.1.3"},
    "bmc": {"hosts": [{"hostname": "console-node1", "ip": "10.10.1.11"}]},
    "observability": {
        "remote_prom": {"host": "prometheus-dap-staging.sddc.info", "allow_source_ranges": ["10.10.1.0/24"]},
        "probes": {
            "https": ["https://dap-orchestrator.sddc.info"],
            "dns": ["registry.sddc.info"],
            "icmp": ["10.10.1.11"],
        },
    },
}


def test_values_file_renders_cluster_and_targets():
    text = _render_manifest(DATA_DIR / "kube-prometheus-stack.values.yml", DAP_CONFIG)
    assert "cluster: sddc-dap-k8s" in text
    assert "10.10.1.122:3370" in text  # __LINSTOR_SCRAPE_TARGET__
    assert '["https://dap-orchestrator.sddc.info"]' in text
    # every substitution token resolved (the header comment's literal
    # "__TOKENS__" is documentation, not a token, so check by name)
    for tok in (
        "__CLUSTER_NAME__",
        "__LINSTOR_SCRAPE_TARGET__",
        "__BLACKBOX_HTTPS_TARGETS__",
        "__BLACKBOX_ICMP_TARGETS__",
        "__MIKROTIK_HOST__",
        "__BMC_IP_TARGETS__",
    ):
        assert tok not in text


def test_values_file_grafana_disabled_no_lab_literals():
    text = _render_manifest(DATA_DIR / "kube-prometheus-stack.values.yml", DAP_CONFIG)
    assert "grafana:\n  enabled: false" in text
    # one global Grafana on lab-current - no dap-staging grafana svc/IP
    assert "LoadBalancer" not in text
    assert "10.10.1.50" not in text


def test_remote_ingress_tokens_substituted():
    text = _render_manifest(DATA_DIR / "prometheus-remote-ingress.yml", DAP_CONFIG)
    assert "prometheus-dap-staging.sddc.info" in text
    assert 'whitelist-source-range: "10.10.1.0/24"' in text
    assert "__REMOTE_PROM_HOST__" not in text and "__REMOTE_PROM_ALLOW_RANGES__" not in text


def test_redfish_nodes_json_is_data_driven():
    text = _render_manifest(DATA_DIR / "redfish-exporter.yml", DAP_CONFIG)
    assert '{"hostname": "console-node1", "ip": "10.10.1.11"}' in text
    assert "__BMC_NODES_JSON__" not in text


def test_lab_current_argocd_manifest_has_full_parity():
    """The ArgoCD manifest (lab-current) must carry the same scrape
    configs + etcd-mTLS + alertmanagerConfig selector as the Helm values
    so lab-current is not a second-class observability citizen."""
    from sddc.config import load_cluster_config

    cfg = load_cluster_config(cluster="lab-current")
    text = _render_manifest(DATA_DIR / "kube-prometheus-stack.yml", cfg)
    for job in ("linstor-controller", "blackbox-https", "snmp-mikrotik", "ipmi"):
        assert f"job_name: '{job}'" in text
    assert "kube-etcd-client-certs/healthcheck-client.crt" in text
    assert "alertmanagerConfigSelector" in text
    # data tokens resolved (the post-render command still fills the
    # __GRAFANA_ADMIN_PASSWORD__ placeholder, so allow that one)
    for tok in ("__LINSTOR_SCRAPE_TARGET__", "__BLACKBOX_HTTPS_TARGETS__", "__MIKROTIK_HOST__", "__BMC_IP_TARGETS__"):
        assert tok not in text
