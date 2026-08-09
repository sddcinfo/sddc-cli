"""Tests for the cluster cert SAN generator.

Hermetic - runs `openssl` locally only. Skips if openssl isn't on PATH
(required tooling on any real mgmt host but we don't want CI to choke
in a stripped container).
"""

from __future__ import annotations

import shutil
import subprocess
from types import SimpleNamespace

import pytest

import sddc.cli  # noqa: F401  - Resolve circular import via cli before next line.
from sddc.commands.cluster import _generate_cluster_cert_with_sans

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not on PATH")


def _node(host: str, ip: str) -> SimpleNamespace:
    return SimpleNamespace(os_hostname=host, os_ip=ip, hostname=host)


def _read_sans(cert_pem: str) -> str:
    """Return the text of `openssl x509 -text` for the cert PEM."""
    proc = subprocess.run(
        ["openssl", "x509", "-noout", "-text"],
        input=cert_pem,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout


def test_cert_includes_all_node_ips_and_hostnames() -> None:
    nodes = [
        _node("node1", "10.10.1.21"),
        _node("node2", "10.10.1.22"),
        _node("node3", "10.10.1.23"),
        _node("node4", "10.10.1.24"),
    ]
    cert_pem, key_pem = _generate_cluster_cert_with_sans(nodes)
    assert "BEGIN CERTIFICATE" in cert_pem
    assert "END CERTIFICATE" in cert_pem
    assert "EC PRIVATE KEY" in key_pem or "PRIVATE KEY" in key_pem

    text = _read_sans(cert_pem)
    # All node IPs.
    for ip in ["10.10.1.21", "10.10.1.22", "10.10.1.23", "10.10.1.24"]:
        assert f"IP Address:{ip}" in text, f"missing SAN for {ip}\n{text}"
    # All node hostnames.
    for h in ["node1", "node2", "node3", "node4"]:
        assert f"DNS:{h}" in text, f"missing SAN for {h}\n{text}"
    # localhost / loopback baked in too.
    assert "DNS:localhost" in text
    assert "IP Address:127.0.0.1" in text


def test_cert_handles_node_missing_hostname_or_ip(tmp_path) -> None:
    """If a config has nodes with empty os_hostname or os_ip, just skip
    those entries - don't blow up generation."""
    nodes = [
        _node("node1", "10.10.1.21"),
        _node("", "10.10.1.22"),  # missing hostname
        _node("node3", ""),  # missing ip
    ]
    cert_pem, _ = _generate_cluster_cert_with_sans(nodes)
    text = _read_sans(cert_pem)
    assert "IP Address:10.10.1.21" in text
    assert "IP Address:10.10.1.22" in text
    assert "DNS:node1" in text
    assert "DNS:node3" in text
    # Empty entries shouldn't appear as DNS:"" or IP::
    assert "DNS:\n" not in text
    assert "IP Address::" not in text  # malformed


def test_cert_subject_cn_is_sddc_cluster() -> None:
    nodes = [_node("node1", "10.10.1.21")]
    cert_pem, _ = _generate_cluster_cert_with_sans(nodes)
    text = _read_sans(cert_pem)
    assert "CN = sddc-cluster" in text or "CN=sddc-cluster" in text
