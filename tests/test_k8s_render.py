"""Tests for k8s manifest rendering."""

from pathlib import Path

from sddc.commands.k8s import _render_manifest

# Minimal config matching cluster-config.json structure
DEFAULT_CONFIG = {
    "cluster": {"domain": "sddc.info"},
    "metallb": {
        "pool_start": "10.10.1.50",
        "pool_end": "10.10.1.79",
        "grafana_ip": "10.10.1.50",
        "alertmanager_ip": "10.10.1.51",
        "ingress_ip": "10.10.1.60",
    },
    "linstor": {
        "controller_ip": "10.10.1.122",
        "controller_port": 3370,
    },
    "kubernetes": {"cluster_name": "sddc-k8s"},
}

CUSTOM_CONFIG = {
    "cluster": {"domain": "example.com"},
    "metallb": {
        "pool_start": "192.168.1.50",
        "pool_end": "192.168.1.79",
        "grafana_ip": "192.168.1.50",
        "alertmanager_ip": "192.168.1.51",
        "ingress_ip": "192.168.1.60",
    },
    "linstor": {
        "controller_ip": "192.168.1.100",
        "controller_port": 3371,
    },
    "kubernetes": {"cluster_name": "my-cluster"},
}

DATA_DIR = Path(__file__).parent.parent / "src" / "sddc" / "data" / "k8s"


class TestRenderManifest:
    """Test _render_manifest() template rendering."""

    def test_default_config_is_identity(self):
        """With default config values, rendering should produce original content."""
        manifest = DATA_DIR / "metallb-ip-pool.yml"
        if not manifest.exists():
            return  # Skip if data files not present
        original = manifest.read_text()
        rendered = _render_manifest(manifest, DEFAULT_CONFIG)
        assert rendered == original

    def test_custom_domain_replaces(self):
        """Non-default domain should replace all domain references."""
        manifest = DATA_DIR / "application-ingresses.yml"
        if not manifest.exists():
            return
        rendered = _render_manifest(manifest, CUSTOM_CONFIG)
        assert "example.com" in rendered
        assert "sddc.info" not in rendered

    def test_custom_metallb_ips(self):
        """Non-default MetalLB IPs should be substituted."""
        manifest = DATA_DIR / "metallb-ip-pool.yml"
        if not manifest.exists():
            return
        rendered = _render_manifest(manifest, CUSTOM_CONFIG)
        assert "192.168.1.50-192.168.1.79" in rendered
        assert "10.10.1.50-10.10.1.79" not in rendered

    def test_custom_linstor_controller(self):
        """Non-default Linstor controller should be substituted."""
        manifest = DATA_DIR / "piraeus-linstor-cluster.yml"
        if not manifest.exists():
            return
        rendered = _render_manifest(manifest, CUSTOM_CONFIG)
        assert "http://192.168.1.100:3371" in rendered
        assert "http://10.10.1.122:3370" not in rendered

    def test_custom_cluster_name(self):
        """Non-default cluster name should be substituted."""
        manifest = DATA_DIR / "kube-prometheus-stack.yml"
        if not manifest.exists():
            return
        rendered = _render_manifest(manifest, CUSTOM_CONFIG)
        assert "cluster: my-cluster" in rendered
