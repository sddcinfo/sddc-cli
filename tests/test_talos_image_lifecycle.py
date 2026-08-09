"""Hermetic tests for Talos v1.13 image lifecycle commands.

No real Talos nodes, no factory.talos.dev, no `talosctl` invocations.
Mocks `sddc.tools.talosctl` at the module-import boundary.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

# Resolve circular import via cli, matching repo convention.
import sddc.cli  # noqa: F401
from sddc.commands import talos as talos_mod
from sddc.commands.talos import bundle as bundle_cmd
from sddc.commands.talos import image_import_cmd
from sddc.commands.talos import pre_pull as pre_pull_cmd


def _wrap(cfg: dict, name: str = "lab-current") -> dict:
    """Wrap a flat cluster dict in the nested cluster-config schema."""
    return {"default_cluster": name, "clusters": {name: cfg}}


@pytest.fixture
def fake_config_dir(tmp_path: Path) -> Path:
    """Write a minimal cluster-config.json with a talos section."""
    cfg = {
        "cluster": {"name": "test", "domain": "example", "gateway": "10.0.0.1", "dns": "10.0.0.1"},
        "vms": {
            "control_plane": [
                {"name": "k8s-control-1", "host": "n1", "ip": "10.0.0.31", "cpu": 4, "memory": "8GB", "disk": "32GB"},
                {"name": "k8s-control-2", "host": "n2", "ip": "10.0.0.32", "cpu": 4, "memory": "8GB", "disk": "32GB"},
            ],
            "workers": [
                {"name": "k8s-worker-1", "host": "n1", "ip": "10.0.0.40", "cpu": 6, "memory": "16GB", "disk": "64GB"},
            ],
        },
        "registry": {},
        "images": {"incus_os_iso": "/dev/null", "talos_image": "/dev/null", "http_base": "http://x"},
        "credentials": {"redfish_file": "/dev/null", "ssh_key": "/dev/null"},
        "talos": {
            "airgap_mode": "experimental",
            "schematic": {
                "id": "test-schematic",
                "extensions": ["ghcr.io/siderolabs/drbd"],
                "overlays": [],
            },
            "preload_images": [
                {"ref": "registry.k8s.io/pause", "namespace": "cri", "digest": ""},
                {"ref": "docker.io/library/redis:8.2.3-alpine", "namespace": "cri", "digest": ""},
            ],
        },
    }
    config_path = tmp_path / "cluster-config.json"
    config_path.write_text(json.dumps(_wrap(cfg)))
    return tmp_path


def _invoke(cmd, args, config_dir: Path):
    """Invoke a Click command with our fake config_dir attached to ctx.obj."""

    class _FakeCtxObj:
        def __init__(self, cd):
            self.config_dir = str(cd)
            self.json_mode = False
            self.verbose = False

    runner = CliRunner()
    return runner.invoke(cmd, args, obj=_FakeCtxObj(config_dir))


# ---------------------------------------------------------------------------
# pre-pull
# ---------------------------------------------------------------------------


def test_pre_pull_fans_out_across_nodes_and_images(fake_config_dir: Path) -> None:
    """3 nodes × 2 images = 6 image_pull calls."""
    calls = []

    def fake_pull(node_ip, image_ref, namespace="system", timeout=600, **kw):
        calls.append((node_ip, image_ref, namespace))
        return True, "ok", ""

    with patch.object(talos_mod, "image_pull", side_effect=fake_pull):
        result = _invoke(pre_pull_cmd, ["--all", "--workers", "2"], fake_config_dir)

    assert result.exit_code == 0, result.output
    assert len(calls) == 6, f"expected 6 calls (3 nodes × 2 images), got {len(calls)}: {calls}"
    # Every node IP should appear at least once.
    pulled_node_ips = {c[0] for c in calls}
    assert pulled_node_ips == {"10.0.0.31", "10.0.0.32", "10.0.0.40"}
    # Every image ref should appear at least once.
    pulled_refs = {c[1] for c in calls}
    assert pulled_refs == {"registry.k8s.io/pause", "docker.io/library/redis:8.2.3-alpine"}


def test_pre_pull_image_overrides(fake_config_dir: Path) -> None:
    """Positional image refs override the config list."""
    calls = []

    def fake_pull(node_ip, image_ref, namespace="system", timeout=600, **kw):
        calls.append((node_ip, image_ref, namespace))
        return True, "", ""

    with patch.object(talos_mod, "image_pull", side_effect=fake_pull):
        result = _invoke(
            pre_pull_cmd,
            ["--node", "k8s-control-1", "docker.io/library/foo:bar"],
            fake_config_dir,
        )

    assert result.exit_code == 0, result.output
    # 1 node × 1 image override = 1 call.
    assert calls == [("10.0.0.31", "docker.io/library/foo:bar", "cri")]


def test_pre_pull_unknown_node_fails_fast(fake_config_dir: Path) -> None:
    with patch.object(talos_mod, "image_pull", side_effect=AssertionError("should not be called")):
        result = _invoke(pre_pull_cmd, ["--node", "nonexistent"], fake_config_dir)
    assert result.exit_code != 0
    assert "Unknown VM name" in result.output or "Unknown VM name" in str(result.exception or "")


def test_pre_pull_propagates_failures(fake_config_dir: Path) -> None:
    """If any pull fails, the command exits non-zero."""

    def flaky_pull(node_ip, image_ref, namespace="system", timeout=600, **kw):
        # Fail on a specific image so the failure is deterministic.
        if "redis" in image_ref:
            return False, "", "registry unreachable"
        return True, "", ""

    with patch.object(talos_mod, "image_pull", side_effect=flaky_pull):
        result = _invoke(pre_pull_cmd, ["--all"], fake_config_dir)

    assert result.exit_code != 0
    assert "FAIL" in result.output
    assert "registry unreachable" in result.output


# ---------------------------------------------------------------------------
# bundle
# ---------------------------------------------------------------------------


def test_bundle_strict_extensions_refuses_empty_list(tmp_path: Path) -> None:
    """If schematic.extensions is [], strict mode aborts."""
    cfg = {
        "vms": {"control_plane": [], "workers": []},
        "talos": {
            "schematic": {"extensions": [], "overlays": []},
            "preload_images": [],
        },
    }
    (tmp_path / "cluster-config.json").write_text(json.dumps(_wrap(cfg)))

    with patch.object(talos_mod, "images_talos_bundle", side_effect=AssertionError("should not be called")):
        result = _invoke(bundle_cmd, ["--out", str(tmp_path / "out.tar.gz")], tmp_path)

    assert result.exit_code != 0
    msg = result.output + str(result.exception or "")
    assert "extensions is empty" in msg


def test_bundle_passes_schematic_to_talosctl(fake_config_dir: Path) -> None:
    """Bundle command threads the configured extensions through."""
    captured_kwargs = {}

    def fake_bundle(out_path, *, extensions=None, overlays=None, version=None, timeout=600):
        captured_kwargs["out"] = out_path
        captured_kwargs["extensions"] = extensions
        captured_kwargs["overlays"] = overlays
        # Simulate talosctl writing the file so the command's existence check passes.
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"fake-bundle")
        return True, "wrote bundle", ""

    out = fake_config_dir / "talos-bundle.tar.gz"
    with patch.object(talos_mod, "images_talos_bundle", side_effect=fake_bundle):
        result = _invoke(bundle_cmd, ["--out", str(out)], fake_config_dir)

    assert result.exit_code == 0, result.output
    assert captured_kwargs["extensions"] == ["ghcr.io/siderolabs/drbd"]
    # No overlays in fixture → False (explicit opt-out, not None).
    assert captured_kwargs["overlays"] is False
    assert out.exists()


def test_bundle_no_strict_extensions_allows_empty(tmp_path: Path) -> None:
    cfg = {
        "vms": {"control_plane": [], "workers": []},
        "talos": {
            "schematic": {"extensions": [], "overlays": []},
            "preload_images": [],
        },
    }
    (tmp_path / "cluster-config.json").write_text(json.dumps(_wrap(cfg)))

    def fake_bundle(out_path, **kw):
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"fake")
        return True, "", ""

    out = tmp_path / "out.tar.gz"
    with patch.object(talos_mod, "images_talos_bundle", side_effect=fake_bundle):
        result = _invoke(
            bundle_cmd,
            ["--out", str(out), "--no-strict-extensions"],
            tmp_path,
        )
    assert result.exit_code == 0, result.output


def test_bundle_fails_when_talosctl_says_ok_but_writes_nothing(fake_config_dir: Path) -> None:
    """A talosctl 'success' that doesn't produce the file is a hard fail."""

    def lying_bundle(out_path, **kw):
        return True, "lies", ""

    out = fake_config_dir / "missing.tar.gz"
    with patch.object(talos_mod, "images_talos_bundle", side_effect=lying_bundle):
        result = _invoke(bundle_cmd, ["--out", str(out)], fake_config_dir)

    assert result.exit_code != 0
    assert "does not exist" in result.output or "does not exist" in str(result.exception or "")


# ---------------------------------------------------------------------------
# image-import
# ---------------------------------------------------------------------------


def test_image_import_fans_out(fake_config_dir: Path) -> None:
    fake_bundle = fake_config_dir / "bundle.tar.gz"
    fake_bundle.write_bytes(b"bundle-data")

    calls = []

    def fake_import(node_ip, tarball_path, namespace="system", timeout=600, **kw):
        calls.append((node_ip, str(tarball_path), namespace))
        return True, "", ""

    def fake_list(node_ip, namespace=None, **kw):
        return True, "NODE\nimage1\nimage2\n", ""

    with (
        patch.object(talos_mod, "image_import", side_effect=fake_import),
        patch.object(talos_mod, "image_list", side_effect=fake_list),
    ):
        result = _invoke(
            image_import_cmd,
            ["--bundle", str(fake_bundle), "--all", "--namespace", "system"],
            fake_config_dir,
        )

    assert result.exit_code == 0, result.output
    # 3 nodes → 3 imports.
    assert len(calls) == 3
    assert all(c[2] == "system" for c in calls)
    assert "k8s-control-1 system: 2 images" in result.output


def test_image_import_propagates_failure(fake_config_dir: Path) -> None:
    fake_bundle = fake_config_dir / "bundle.tar.gz"
    fake_bundle.write_bytes(b"x")

    def flaky(node_ip, tarball_path, namespace="system", timeout=600, **kw):
        if node_ip == "10.0.0.40":
            return False, "", "out of disk"
        return True, "", ""

    with (
        patch.object(talos_mod, "image_import", side_effect=flaky),
        patch.object(talos_mod, "image_list", return_value=(True, "", "")),
    ):
        result = _invoke(
            image_import_cmd,
            ["--bundle", str(fake_bundle), "--all"],
            fake_config_dir,
        )

    assert result.exit_code != 0
    assert "out of disk" in result.output


# ---------------------------------------------------------------------------
# Schematic guard: registry default behavior is unchanged
# ---------------------------------------------------------------------------


def test_vm_mac_is_deterministic_and_kvm_prefixed() -> None:
    """Same IP must always yield the same MAC; OUI must be 52:54:00."""
    from sddc.commands.talos import _vm_mac

    assert _vm_mac("10.10.1.31") == "52:54:00:0a:01:1f"
    assert _vm_mac("10.10.1.31") == _vm_mac("10.10.1.31")  # idempotent
    assert _vm_mac("10.10.1.43") != _vm_mac("10.10.1.40")  # injective per /24
    assert _vm_mac("10.10.1.43").startswith("52:54:00:")


def test_vm_mac_rejects_invalid_ipv4() -> None:
    from sddc.commands.talos import _vm_mac

    with pytest.raises(Exception, match="Invalid IPv4"):
        _vm_mac("not-an-ip")


def test_write_dnsmasq_reservations_emits_dhcp_host_lines(tmp_path: Path) -> None:
    """File contents and reload-side-effects under the writable path."""
    from sddc.commands import talos as t

    target = tmp_path / "sddc-talos.conf"
    vms = [
        {"name": "k8s-control-1", "ip": "10.10.1.31"},
        {"name": "k8s-worker-1", "ip": "10.10.1.40"},
    ]

    # Patch out the reload subprocess call so the test doesn't need sudo.
    runner = CliRunner()
    with runner.isolation():
        with patch.object(t.subprocess, "run", return_value=type("R", (), {"returncode": 1})()):
            t._write_dnsmasq_reservations(vms, path=str(target))

    contents = target.read_text()
    assert "dhcp-host=52:54:00:0a:01:1f,10.10.1.31,k8s-control-1,infinite" in contents
    assert "dhcp-host=52:54:00:0a:01:28,10.10.1.40,k8s-worker-1,infinite" in contents


def test_legacy_registry_mirror_is_gone() -> None:
    """K8S_BOOTSTRAP_IMAGES, setup-registry, and _get_vm_dhcp_ips were
    ripped out in Phase B; there is one airgap path now (seed-mirror to
    bundle → image-import). If any of these come back, something
    re-introduced a parallel legacy code path."""
    assert not hasattr(talos_mod, "K8S_BOOTSTRAP_IMAGES")
    assert not hasattr(talos_mod, "setup_registry")
    assert not hasattr(talos_mod, "_get_vm_dhcp_ips")
