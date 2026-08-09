"""Tests for seed tar generation."""

import io
import tarfile

import pytest

from sddc.config import Node
from sddc.seed import build_seed_tar


@pytest.fixture
def mock_node():
    return Node(
        hostname="console-node1",
        console_ip="10.10.1.11",
        os_ip="10.10.1.21",
        os_mac="ac:1f:6b:6c:5a:76",
        os_hostname="node1",
        storage_ip="10.10.2.21",
        storage_mac="ac:1f:6b:6c:5d:5c",
        boot_disk="sda",
        boot_disk_id="ata-SuperMicro_SSD_SMC0515D93017CHK2200",
    )


@pytest.fixture
def mock_client_cert(tmp_path):
    cert_path = tmp_path / "client.crt"
    cert_path.write_text("-----BEGIN CERTIFICATE-----\nTESTDATA\n-----END CERTIFICATE-----\n")
    return str(cert_path)


def test_seed_tar_contains_five_files(mock_node, mock_client_cert):
    """Seed tar must contain exactly 5 files (no provider.yaml -- set-offline sets provider after install)."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        names = sorted(tar.getnames())
    assert names == sorted(
        [
            "install.yaml",
            "applications.yaml",
            "incus.yaml",
            "network.yaml",
            "update.yaml",
        ]
    )


def test_update_yaml_disables_auto_updates(mock_node, mock_client_cert):
    """update.yaml must set check_frequency to never."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("update.yaml").read().decode()
    assert 'check_frequency: "never"' in content


def test_install_yaml_has_size_and_sort_filters(mock_node, mock_client_cert):
    """install.yaml must constrain target by max_size+min_size+sort_order
    so the IncusOS installer cannot pick a 1 TiB Samsung NVMe over the
    ~60 GiB SATA boot SSD. Filters key on device.Size (reliably populated
    by lsblk -b in the install env) rather than device.ID (which has been
    empirically empty for SATA in some installer-env util-linux builds,
    causing the candidate to get pre-filtered)."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("install.yaml").read().decode()
    assert "force_install: true" in content
    assert 'max_size: "100GiB"' in content
    assert 'min_size: "20GiB"' in content
    assert 'sort_order: "smallest"' in content


def test_network_yaml_has_node_ips(mock_node, mock_client_cert):
    """network.yaml must contain the node's management and storage IPs."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("network.yaml").read().decode()
    assert "10.10.1.21/24" in content
    assert "10.10.2.21/24" in content


def test_incus_yaml_leader_has_client_cert(mock_node, mock_client_cert):
    """Leader incus.yaml must embed the client certificate + apply_defaults."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert)  # default is_cluster_leader=True
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("incus.yaml").read().decode()
    assert "TESTDATA" in content
    assert "apply_defaults: true" in content
    assert "preseed:" in content
    assert "mgmt-admin" in content


def test_incus_yaml_joiner_has_no_defaults_but_keeps_trust(mock_node, mock_client_cert):
    """Joiner incus.yaml must opt OUT of apply_defaults so the cluster
    join can distribute networks/pools without colliding, BUT still
    preseed the mgmt-admin trust cert + core.https_address. Without the
    cert, PUT /1.0/cluster on the joiner returns 403 'not authorized'
    and the join never starts - the cluster_token in the body is not
    enough auth in current Incus.

    Per upstream incus-os api/seed/incus.go: ApplyDefaults and Preseed
    are independent fields. Per upstream IncusOS tutorial
    doc/tutorials/incus-cluster.md: joiner image must NOT have 'Apply
    default configuration' enabled (so no preexisting networks/pools)."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert, is_cluster_leader=False)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("incus.yaml").read().decode()
    assert "apply_defaults: false" in content
    # Trust cert + listen address ARE preseeded so cluster-join can
    # call PUT /1.0/cluster with the operator's client cert.
    assert "preseed:" in content
    assert "mgmt-admin" in content
    assert "TESTDATA" in content
    assert "core.https_address" in content


def test_seed_tar_no_storage_mac_raises(mock_client_cert):
    """build_seed_tar must raise if node has no storage_mac."""
    node = Node(
        hostname="console-node1",
        console_ip="10.10.1.11",
        os_ip="10.10.1.21",
        os_mac="aa:bb:cc:dd:ee:ff",
        os_hostname="node1",
        storage_ip="10.10.2.21",
        storage_mac="",
        boot_disk="sda",
        boot_disk_id="test-disk",
    )
    with pytest.raises(ValueError, match="storage_mac"):
        build_seed_tar(node, client_cert_path=mock_client_cert)


@pytest.fixture
def mock_mirror_cert(tmp_path):
    cert_path = tmp_path / "mirror.crt"
    cert_path.write_text("-----BEGIN CERTIFICATE-----\nMIRRORCERTDATAabc123\n-----END CERTIFICATE-----\n")
    return str(cert_path)


def test_seed_tar_with_provider_url_has_six_files(mock_node, mock_client_cert):
    """Seed tar with provider_url must contain 6 files including provider.yaml."""
    data = build_seed_tar(
        mock_node,
        client_cert_path=mock_client_cert,
        provider_url="http://10.10.1.1/incusos-mirror/os",
    )
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        names = sorted(tar.getnames())
    assert names == sorted(
        [
            "install.yaml",
            "applications.yaml",
            "incus.yaml",
            "network.yaml",
            "update.yaml",
            "provider.yaml",
        ]
    )


def test_seed_tar_without_provider_url_has_five_files(mock_node, mock_client_cert):
    """Seed tar without provider_url must contain exactly 5 files."""
    data = build_seed_tar(mock_node, client_cert_path=mock_client_cert, provider_url=None)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        names = sorted(tar.getnames())
    assert len(names) == 5
    assert "provider.yaml" not in names
    # security.yaml was retired (the old "inject mirror CA via seed" path was
    # never honoured by incus-osd - see lxc/incus-os internal/seed/, which has
    # no security.go). The replacement is HTTP-served local mirror via
    # provider.yaml.
    assert "security.yaml" not in names


def test_provider_yaml_points_at_local_mirror(mock_node, mock_client_cert):
    """provider.yaml must select the images provider with the configured
    server_url AND embed the upstream IncusOS root CA in update_ca -
    without that, sjson signature verification fails and apps don't
    install (silent fall-through to no provider data)."""
    data = build_seed_tar(
        mock_node,
        client_cert_path=mock_client_cert,
        provider_url="http://10.10.1.1/incusos-mirror/os",
    )
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tar:
        content = tar.extractfile("provider.yaml").read().decode()
    assert 'name: "images"' in content
    assert "server_url:" in content
    assert "http://10.10.1.1/incusos-mirror/os" in content
    # update_ca must be present and contain a PEM-encoded cert.
    assert "update_ca:" in content
    assert "BEGIN CERTIFICATE" in content
    assert "END CERTIFICATE" in content
