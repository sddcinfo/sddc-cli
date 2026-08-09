"""Hermetic tests for the LINSTOR safety gates added in Phase 3.

Covers:
* prepare-storage --yes-i-know-this-wipes confirmation gate
* prepare-storage device-plan printing
* prepare-storage --force gate for unexpected signatures
* enable-satellites parallel fan-out + per-node failure surfacing
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

# Resolve circular import via cli, matching repo convention.
import sddc.cli  # noqa: F401
from sddc.commands import linstor as linstor_mod
from sddc.commands.linstor import enable_satellites, prepare_storage
from sddc.tools import linstor as linstor_tools_mod


@pytest.fixture
def fake_config(tmp_path: Path) -> Path:
    """Minimal cluster + nodes config for the linstor commands."""
    (tmp_path / "cluster-config.json").write_text(
        json.dumps(
            {
                "default_cluster": "lab-current",
                "clusters": {
                    "lab-current": {
                        "cluster": {"name": "t", "domain": "x", "gateway": "10.0.0.1", "dns": "10.0.0.1"},
                        "linstor": {"zfs_pool": "nvme", "zfs_volume": "linstor"},
                    }
                },
            }
        )
    )
    (tmp_path / "nodes.json").write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "hostname": "node1",
                        "os_hostname": "node1",
                        "os_ip": "10.0.0.21",
                        "console_ip": "10.0.0.11",
                        "boot_disk_id": "/dev/disk/by-id/sda",
                    },
                    {
                        "hostname": "node2",
                        "os_hostname": "node2",
                        "os_ip": "10.0.0.22",
                        "console_ip": "10.0.0.12",
                        "boot_disk_id": "/dev/disk/by-id/sda",
                    },
                ]
            }
        )
    )
    return tmp_path


def _invoke(cmd, args, config_dir: Path):
    class _Obj:
        def __init__(self, cd):
            self.config_dir = str(cd)
            self.json_mode = False
            self.verbose = False

    runner = CliRunner()
    return runner.invoke(cmd, args, obj=_Obj(config_dir))


# ---------------------------------------------------------------------------
# prepare-storage gates
# ---------------------------------------------------------------------------


def _api_two_nodes_with_unassigned_nvme(ip, *args, **kw):
    """Storage state: NVMe drives unassigned, no existing nvme pool."""
    return {
        "metadata": {
            "state": {
                "pools": [],
                "drives": [
                    {
                        "id": f"/dev/disk/by-id/nvme-Samsung-{ip[-1]}",
                        "bus": "nvme",
                        "size_bytes": 1_000_000_000_000,
                    }
                ],
            },
            "config": {},
        }
    }


def _api_two_nodes_with_signatures(ip, *args, **kw):
    """Storage state: drive has unexpected ZFS signatures."""
    return {
        "metadata": {
            "state": {
                "pools": [],
                "drives": [
                    {
                        "id": f"/dev/disk/by-id/nvme-{ip}",
                        "bus": "nvme",
                        "size_bytes": 1_000_000_000_000,
                        "filesystem_signatures": ["zfs-foreign-pool"],
                    }
                ],
            },
            "config": {},
        }
    }


def test_prepare_storage_refuses_without_confirmation(fake_config: Path) -> None:
    with patch.object(linstor_tools_mod, "incus_api", side_effect=_api_two_nodes_with_unassigned_nvme):
        result = _invoke(prepare_storage, [], fake_config)
    assert result.exit_code != 0
    msg = result.output + str(result.exception or "")
    assert "Pass --yes-i-know-this-wipes" in msg
    assert "DEVICE WIPE PLAN" in result.output


def test_prepare_storage_prints_device_plan(fake_config: Path) -> None:
    with patch.object(linstor_tools_mod, "incus_api", side_effect=_api_two_nodes_with_unassigned_nvme):
        result = _invoke(prepare_storage, [], fake_config)
    # Plan should list both nodes with their drives by-id.
    assert "Node node1:" in result.output
    assert "Node node2:" in result.output
    assert "nvme-Samsung-1" in result.output
    assert "nvme-Samsung-2" in result.output


def test_prepare_storage_refuses_unexpected_signatures_without_force(fake_config: Path) -> None:
    with patch.object(linstor_tools_mod, "incus_api", side_effect=_api_two_nodes_with_signatures):
        result = _invoke(prepare_storage, ["--yes-i-know-this-wipes"], fake_config)
    assert result.exit_code != 0
    msg = result.output + str(result.exception or "")
    assert "[UNEXPECTED-SIGNATURE]" in result.output
    assert "Refusing to wipe" in msg


def test_prepare_storage_skips_already_prepared_nodes(fake_config: Path) -> None:
    """If a node already has the pool + linstor volume, it's reported as
    skipped and we don't reach the wipe gate (no actionable plan)."""

    def already_prepared(ip, *args, **kw):
        return {
            "metadata": {
                "state": {
                    "pools": [
                        {
                            "name": "nvme",
                            "volumes": [{"name": "linstor", "use": "linstor"}],
                        }
                    ],
                    "drives": [],
                },
                "config": {},
            }
        }

    with patch.object(linstor_tools_mod, "incus_api", side_effect=already_prepared):
        result = _invoke(prepare_storage, [], fake_config)
    assert result.exit_code == 0, result.output
    assert "already exists" in result.output
    assert "Nothing to do" in result.output


# ---------------------------------------------------------------------------
# enable-satellites parallel fan-out
# ---------------------------------------------------------------------------


def test_enable_satellites_calls_each_node(fake_config: Path) -> None:
    seen_ips = []

    def fake_api(ip, path, method=None, payload=None):
        seen_ips.append((ip, path, method))
        return {"error_code": 0}

    with patch.object(linstor_mod, "incus_api", side_effect=fake_api):
        result = _invoke(enable_satellites, ["--workers", "2"], fake_config)

    assert result.exit_code == 0, result.output
    # Both node IPs called exactly once for /os/1.0/services/linstor PUT.
    target_calls = [c for c in seen_ips if c[1] == "/os/1.0/services/linstor"]
    assert sorted(c[0] for c in target_calls) == ["10.0.0.21", "10.0.0.22"]
    assert all(c[2] == "PUT" for c in target_calls)


def test_deploy_controller_refuses_without_prebuilt_image(fake_config: Path) -> None:
    """deploy-controller must hard-fail if the local image alias is missing."""
    from sddc.commands.linstor import deploy_controller

    def fake_incus_cmd(args, **kw):
        if args[:2] == ["image", "list"]:
            return True, "[]", ""
        return True, "", ""

    with patch.object(linstor_mod, "incus_cmd", side_effect=fake_incus_cmd):
        result = _invoke(deploy_controller, [], fake_config)
    assert result.exit_code != 0
    msg = result.output + str(result.exception or "")
    assert "build-controller-image" in msg


def test_deploy_controller_refuses_existing_container_without_data_volume(
    fake_config: Path,
) -> None:
    """If the controller container exists but its `linstor-data` device
    is not attached, refuse to start - that would silently use the
    ephemeral root for the H2 database."""
    from sddc.commands.linstor import deploy_controller

    def fake_incus_cmd(args, **kw):
        if args[:2] == ["image", "list"]:
            return True, '[{"aliases": [{"name": "sddc/linstor-controller"}]}]', ""
        if args[:3] == ["storage", "volume", "list"]:
            return True, '[{"name": "linstor-controller-data", "type": "custom"}]', ""
        if args[:2] == ["list", "--format"]:
            return True, '[{"name": "linstor-controller", "status": "Stopped"}]', ""
        if args[:3] == ["config", "device", "show"]:
            # No linstor-data device present.
            return True, "eth0:\n  nictype: bridged\n", ""
        return True, "", ""

    with patch.object(linstor_mod, "incus_cmd", side_effect=fake_incus_cmd):
        result = _invoke(deploy_controller, [], fake_config)
    assert result.exit_code != 0
    msg = result.output + str(result.exception or "")
    assert "linstor-data" in msg
    assert "Refusing to start" in msg


def test_enable_satellites_surfaces_partial_failures(fake_config: Path) -> None:
    def flaky(ip, path, method=None, payload=None):
        if ip == "10.0.0.22":
            return {"error_code": 500, "error": "satellite-port-busy"}
        return {"error_code": 0}

    with patch.object(linstor_mod, "incus_api", side_effect=flaky):
        result = _invoke(enable_satellites, [], fake_config)
    assert result.exit_code != 0
    assert "satellite-port-busy" in result.output
    assert "node2" in result.output  # listed in failure summary
