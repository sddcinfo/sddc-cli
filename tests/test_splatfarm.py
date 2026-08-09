"""sddc splatfarm group + the cloud/x86 preflight profile.

Pins the two behaviors the GB10-first → amd-gaming-as-cloud plan depends on:
the cloud profile must NOT reject an x86_64 GPU box, and the profile → values
overlay mapping must stay aligned with the chart's overlays.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from sddc.commands.k3s._checks import _check_arch_profile


def _splatfarm_chart_available() -> bool:
    """The splatfarm Helm chart lives in the sibling splatfarm repo, which is not
    checked out in every environment (CI runs sddc-cli alone). Skip the chart-
    dependent posture tests when it is absent rather than erroring on a missing
    sibling repo; they still run wherever the chart is present (dev, appliance)."""
    try:
        from sddc.commands.splatfarm._core import _chart_dir

        _chart_dir()
    except Exception:
        return False
    return True


requires_splatfarm_chart = pytest.mark.skipif(
    not _splatfarm_chart_available(),
    reason="splatfarm Helm chart not present (sibling splatfarm repo not checked out)",
)


class TestCheckArchProfile:
    def test_gb10_requires_aarch64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="x86_64\n", returncode=0)
            ok, detail = _check_arch_profile("gb10")
            assert ok is False
            assert "x86_64" in detail

    def test_gb10_accepts_aarch64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="aarch64\n", returncode=0)
            ok, _ = _check_arch_profile("gb10")
            assert ok is True

    def test_cloud_accepts_x86_64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="x86_64\n", returncode=0)
            ok, detail = _check_arch_profile("cloud")
            assert ok is True
            assert detail == "x86_64"

    def test_cloud_accepts_aarch64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="aarch64\n", returncode=0)
            ok, _ = _check_arch_profile("cloud")
            assert ok is True

    def test_cloud_rejects_unknown_arch(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="riscv64\n", returncode=0)
            ok, detail = _check_arch_profile("cloud")
            assert ok is False
            assert "riscv64" in detail


class TestSplatfarmProfiles:
    def test_profile_values_mapping_matches_chart_overlays(self) -> None:
        from sddc.commands.splatfarm._core import PROFILE_VALUES

        assert PROFILE_VALUES == {
            "local": None,  # base values.yaml (CPU / fake stages)
            "home": "values-home.yaml",  # amd-gaming on the home LAN: GPU + LAN-direct
            "cloud": "values-cloud.yaml",  # amd-gaming / cloud GPU (remote, cloudflared)
            "gb10": "values-gb10.yaml",  # offline aarch64
        }

    def test_profile_command_lists_all_profiles(self) -> None:
        from sddc.commands.splatfarm import splatfarm

        result = CliRunner().invoke(splatfarm, ["profile"])
        assert result.exit_code == 0
        for name in ("local", "home", "cloud", "gb10"):
            assert name in result.output

    def test_group_registers_expected_commands(self) -> None:
        from sddc.commands.splatfarm import splatfarm

        assert set(splatfarm.commands) == {
            "up",
            "down",
            "status",
            "profile",
            "enroll-device",
            "pairing",
            "parity",
            "viewer-url",
            "viewer-ca",
            "ap",
            "mdns",
            "field-status",
            "captive",
        }


class TestSplatfarmParity:
    """M5.0: the amd-gaming(home) <-> GB10(gb10) k3s posture parity gate.

    The ONLY sanctioned divergences are the image arch tag + host storage layout;
    any other drift between the merged overlays must FAIL the check so the two GPU
    boxes can't silently diverge.
    """

    @requires_splatfarm_chart
    def test_live_overlays_are_posture_identical(self) -> None:
        """The shipped home + gb10 overlays differ ONLY on sanctioned axes."""
        from sddc.commands.splatfarm._core import _chart_dir
        from sddc.commands.splatfarm.parity import compute_parity, merged_values

        chart = _chart_dir()
        diffs = compute_parity(merged_values(chart, "home"), merged_values(chart, "gb10"))
        violations = [d for d in diffs if not d["sanctioned"]]
        assert violations == [], f"posture drift between home and gb10: {violations}"
        # The known sanctioned differences are actually present (the check isn't a no-op).
        keys = {d["key"] for d in diffs}
        assert "image.tag" in keys
        assert "storage.working.hostPath" in keys

    @requires_splatfarm_chart
    def test_viewer_port_is_parity_identical(self) -> None:
        """The viewer listener must NOT silently diverge. Post Service-refactor (Part A), the
        in-pod containerPort (viewer.port) AND the exposed Service port (service.viewer.port,
        443) are required-identical across the two boxes; only viewer.sans (per-node cert SANs)
        and the LB-provider axis (service.viewer.type/hostPort) may differ, all sanctioned."""
        from sddc.commands.splatfarm._core import _chart_dir
        from sddc.commands.splatfarm.parity import compute_parity, merged_values

        chart = _chart_dir()
        home = merged_values(chart, "home")
        gb10 = merged_values(chart, "gb10")
        assert home["viewer"]["port"] == gb10["viewer"]["port"]  # in-pod containerPort
        assert home["service"]["viewer"]["port"] == gb10["service"]["viewer"]["port"]  # exposed 443
        diffs = compute_parity(home, gb10)
        viewer_violations = [d for d in diffs if d["key"].startswith("viewer.") and not d["sanctioned"]]
        assert viewer_violations == [], f"viewer posture drift: {viewer_violations}"
        # Only viewer.sans may differ under viewer.* (per-node cert SANs), and it is sanctioned.
        viewer_diffs = {d["key"] for d in diffs if d["key"].startswith("viewer.")}
        assert viewer_diffs <= {"viewer.sans"}
        # The exposed Service port must NOT be a divergence (only type/hostPort may be).
        svc_port_diffs = [d for d in diffs if d["key"] in ("service.viewer.port", "service.coordinator.port")]
        assert svc_port_diffs == [], f"exposed Service ports must match: {svc_port_diffs}"

    @requires_splatfarm_chart
    def test_parity_command_passes_on_live_overlays(self) -> None:
        from sddc.commands.splatfarm import splatfarm

        result = CliRunner().invoke(splatfarm, ["parity"])
        assert result.exit_code == 0, result.output
        assert "parity OK" in result.output

    def test_compute_parity_flags_posture_drift(self) -> None:
        """A non-sanctioned divergence (e.g. cloudflared flipped on) is a violation."""
        from sddc.commands.splatfarm.parity import compute_parity

        home = {"gpu": {"enabled": True}, "cloudflared": {"enabled": False}}
        gb10 = {"gpu": {"enabled": True}, "cloudflared": {"enabled": True}}
        diffs = compute_parity(home, gb10)
        violations = [d for d in diffs if not d["sanctioned"]]
        assert [d["key"] for d in violations] == ["cloudflared.enabled"]

    def test_compute_parity_allows_sanctioned_axes(self) -> None:
        from sddc.commands.splatfarm.parity import compute_parity

        home = {
            "image": {"tag": "sm86-cuda124-latest"},
            "storage": {
                "working": {"hostPath": "/scratch/splatfarm"},
                "durable": {"enabled": True, "hostPath": "/mnt/splathaus"},
            },
        }
        gb10 = {
            "image": {"tag": "sm121-cuda13-latest"},
            "storage": {
                "working": {"hostPath": "/data/splatfarm"},
                "durable": {"enabled": False, "hostPath": "/mnt/splathaus"},
            },
        }
        diffs = compute_parity(home, gb10)
        assert all(d["sanctioned"] for d in diffs)
        assert [d for d in diffs if not d["sanctioned"]] == []

    def test_compute_parity_ignores_per_deploy_keys(self) -> None:
        from sddc.commands.splatfarm.parity import compute_parity

        home = {"gitCommitSha": "aaa", "image": {"digest": "@sha256:1"}}
        gb10 = {"gitCommitSha": "bbb", "image": {"digest": "@sha256:2"}}
        assert compute_parity(home, gb10) == []
