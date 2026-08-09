"""Security-posture assertions for the monitoring manifests/flow.

Encodes the Codex P0 findings so they cannot silently regress.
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
    "bmc": {"hosts": [{"hostname": "n1", "ip": "10.10.1.11"}]},
    "observability": {
        "remote_prom": {"host": "prometheus-dap-staging.sddc.info", "allow_source_ranges": ["10.10.1.0/24"]},
        "probes": {"https": [], "dns": [], "icmp": []},
    },
}


def test_no_plaintext_etcd_metrics_port():
    """etcd metrics scraped over mTLS, never 0.0.0.0:2381."""
    values = (DATA_DIR / "kube-prometheus-stack.values.yml").read_text()
    assert "0.0.0.0:2381" not in values
    assert ":2381" not in values
    assert "kube-etcd-client-certs" in values
    assert "scheme: https" in values


def test_no_cross_cluster_loadbalancer_exposure():
    """dap-staging Prometheus is mTLS-ingress only - no LB exposure."""
    values = _render_manifest(DATA_DIR / "kube-prometheus-stack.values.yml", DAP_CONFIG)
    assert "LoadBalancer" not in values  # grafana disabled, no prom/am LB
    ing = _render_manifest(DATA_DIR / "prometheus-remote-ingress.yml", DAP_CONFIG)
    assert 'auth-tls-verify-client: "on"' in ing
    assert "auth-tls-secret" in ing
    assert "whitelist-source-range" in ing
    assert "10.10.1.0/24" in ing


def test_blackbox_netraw_block_is_strippable():
    """The exact NET_RAW block deploy-blackbox strips when icmp disabled."""
    manifest = (DATA_DIR / "blackbox-exporter.yml").read_text()
    block = '        securityContext:\n          capabilities:\n            add: ["NET_RAW"]\n'
    assert block in manifest  # exporters.py replaces this exact string


def test_snmp_is_v3_authpriv():
    """deploy-snmp builds an SNMPv3 (SHA+AES) config, never bare v2c."""
    import inspect

    from sddc.commands.monitoring import exporters

    src = inspect.getsource(exporters.deploy_snmp.callback)
    assert "version: 3" in src
    assert "auth_protocol: SHA" in src
    assert "priv_protocol: AES" in src
    assert "enable_snmp_v3" in src
