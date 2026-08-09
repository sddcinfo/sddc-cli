"""Tests for the amd-gaming aidp deployment path + the `sddc aidp` lifecycle.

Covers the platform changes that let one chart + one CLI serve both the GB10
(aarch64, service CIDR 10.96.0.0/12) and amd-gaming (x86_64, drifted service CIDR
10.43.0.0/16): arch-aware k3s binary, profile-shaped k3s config reconcile, the
rebased ClusterIP pin band + preflight, the aidp deploy profile (values overlay +
token source), and the GPU pause/resume state machine.
"""

from __future__ import annotations

import ipaddress
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from sddc.cli import cli
from sddc.output import SddcError

# ---------------------------------------------------------------------------
# Change 1: arch-aware k3s binary URL
# ---------------------------------------------------------------------------


class TestK3sBinaryArch:
    def test_arm64_assets(self, monkeypatch) -> None:
        from sddc.commands.k3s import _core

        monkeypatch.setattr(_core.platform, "machine", lambda: "aarch64")
        assert _core._k3s_binary_asset() == "k3s-arm64"
        assert _core._k3s_sha_asset() == "sha256sum-arm64.txt"
        assert _core._k3s_binary_url().endswith("/k3s-arm64")
        assert _core._k3s_sha_url().endswith("/sha256sum-arm64.txt")

    def test_amd64_assets(self, monkeypatch) -> None:
        from sddc.commands.k3s import _core

        monkeypatch.setattr(_core.platform, "machine", lambda: "x86_64")
        assert _core._k3s_binary_asset() == "k3s"
        assert _core._k3s_sha_asset() == "sha256sum-amd64.txt"
        assert _core._k3s_binary_url().endswith("/k3s")
        assert _core._k3s_sha_url().endswith("/sha256sum-amd64.txt")

    def test_version_pin_unchanged(self, monkeypatch) -> None:
        from sddc.commands.k3s import _core

        monkeypatch.setattr(_core.platform, "machine", lambda: "x86_64")
        assert "v1.35.5+k3s1" in _core._k3s_binary_url()
        assert "v1.35.5+k3s1" in _core._k3s_sha_url()


# ---------------------------------------------------------------------------
# Change 2: k3s config reconcile posture (gb10 rewrites, amd assert-only)
# ---------------------------------------------------------------------------


class TestReconcilePosture:
    def test_gb10_rewrites_on_drift(self, monkeypatch) -> None:
        from sddc.commands.k3s import _config

        monkeypatch.setattr(_config, "_read_live_config", lambda: "")  # empty != template -> drift
        monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: None)
        monkeypatch.setattr(_config, "_detect_ap_iface", lambda: None)
        events: list = []
        monkeypatch.setattr(_config, "_write_k3s_config", lambda: events.append("write"))
        monkeypatch.setattr(_config.subprocess, "run", lambda *a, **k: events.append(("run", a[0])) or MagicMock())

        assert _config.reconcile_k3s_config("gb10") is True
        assert "write" in events
        assert any(isinstance(e, tuple) and "restart" in e[1] for e in events)

    def test_amd_is_assert_only(self, monkeypatch) -> None:
        from sddc.commands.k3s import _config

        monkeypatch.setattr(_config, "_read_live_config", lambda: "traefik + servicelb ON here\n")
        monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: None)
        monkeypatch.setattr(_config, "_detect_ap_iface", lambda: None)

        def boom(*a, **k):
            raise AssertionError("amd reconcile must never rewrite or restart k3s")

        monkeypatch.setattr(_config, "_write_k3s_config", boom)
        monkeypatch.setattr(_config.subprocess, "run", boom)

        assert _config.reconcile_k3s_config("amd") is False

    def test_build_config_non_gb10_returns_live(self, monkeypatch) -> None:
        from sddc.commands.k3s import _config

        monkeypatch.setattr(_config, "_read_live_config", lambda: "live amd config\n")
        assert _config._build_k3s_config("amd") == "live amd config\n"


# ---------------------------------------------------------------------------
# Change 3: pin band base + validate_pins
# ---------------------------------------------------------------------------


class TestPinBand:
    def test_registry_matches_gb10_base(self) -> None:
        from sddc.commands.k3s import registry as reg

        assert reg.aidp_pins_for_base("10.96.0")["aidp-minio"] == ("10.96.0.40", 9000)
        assert reg.REGISTRY[("aidp", "aidp-minio")] == ("10.96.0.40", 9000)
        # The static registry aidp rows are derived from the same offset table.
        for svc, pin in reg.aidp_pins_for_base("10.96.0").items():
            assert reg.REGISTRY[("aidp", svc)] == pin

    def test_rebase_onto_amd_base(self) -> None:
        from sddc.commands.k3s import registry as reg

        rebased = reg.aidp_pins_for_base("10.43.0")
        assert rebased["aidp-minio"] == ("10.43.0.40", 9000)
        assert rebased["aidp-mcp-es"] == ("10.43.0.50", 9096)

    def test_detect_pin_base_from_kubernetes_ip(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        monkeypatch.setattr(reg, "_kubernetes_service_ip", lambda: "10.43.0.1")
        assert reg.detect_pin_base() == "10.43.0"
        monkeypatch.setattr(reg, "_kubernetes_service_ip", lambda: "10.96.0.1")
        assert reg.detect_pin_base() == "10.96.0"

    def test_detect_pin_base_falls_back(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        monkeypatch.setattr(reg, "_kubernetes_service_ip", lambda: None)
        assert reg.detect_pin_base() == "10.96.0"


class TestValidatePins:
    def _cidr(self, monkeypatch, cidr: str) -> None:
        from sddc.commands.k3s import registry as reg

        monkeypatch.setattr(reg, "_service_networks", lambda: [ipaddress.ip_network(cidr)])

    def test_conflict_raises(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        self._cidr(monkeypatch, "10.43.0.0/16")
        monkeypatch.setattr(reg, "_live_service_ip_holders", lambda: {"10.43.0.40": ("other", "foreign-svc")})
        with pytest.raises(SddcError) as e:
            reg.validate_pins("aidp", {"aidp-minio": ("10.43.0.40", 9000)})
        assert "foreign-svc" in str(e.value)

    def test_idempotent_redeploy_ok(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        self._cidr(monkeypatch, "10.43.0.0/16")
        # Same-named Service already owns the pin: an idempotent redeploy is fine.
        monkeypatch.setattr(reg, "_live_service_ip_holders", lambda: {"10.43.0.40": ("aidp", "aidp-minio")})
        reg.validate_pins("aidp", {"aidp-minio": ("10.43.0.40", 9000)})

    def test_free_ip_ok(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        self._cidr(monkeypatch, "10.43.0.0/16")
        monkeypatch.setattr(reg, "_live_service_ip_holders", lambda: {})
        reg.validate_pins("aidp", {"aidp-minio": ("10.43.0.40", 9000)})

    def test_outside_service_cidr_raises(self, monkeypatch) -> None:
        from sddc.commands.k3s import registry as reg

        self._cidr(monkeypatch, "10.43.0.0/16")
        monkeypatch.setattr(reg, "_live_service_ip_holders", lambda: {})
        with pytest.raises(SddcError) as e:
            reg.validate_pins("aidp", {"aidp-minio": ("10.96.0.40", 9000)})
        assert "outside" in str(e.value)


# ---------------------------------------------------------------------------
# Change 4: aidp deploy profile (values overlay + token source + reconcile posture)
# ---------------------------------------------------------------------------


class TestAidpDeployProfile:
    def test_profile_values_map(self) -> None:
        from sddc.commands.k3s.deploy import AIDP_PROFILE_VALUES

        assert AIDP_PROFILE_VALUES == {"gb10": None, "amd": "values-amdgaming.yaml"}

    def test_resolve_profile(self) -> None:
        from sddc.commands.k3s.deploy import _resolve_aidp_profile

        assert _resolve_aidp_profile("gb10") == "gb10"
        assert _resolve_aidp_profile("amd") == "amd"
        # The shared/splatfarm defaults carry no aidp meaning -> GB10 default.
        assert _resolve_aidp_profile("local") == "gb10"
        assert _resolve_aidp_profile("cloud") == "gb10"

    def test_resolve_profile_unknown_is_hard_error(self) -> None:
        from sddc.commands.k3s.deploy import _resolve_aidp_profile

        with pytest.raises(SddcError):
            _resolve_aidp_profile("bogus")

    def _run(self, monkeypatch, tmp_path, profile: str, base: str) -> dict:
        from sddc.commands.aidp import _core as aidp_core
        from sddc.commands.k3s import deploy as dep
        from sddc.commands.k3s import registry as reg

        chart = tmp_path / "chart"
        chart.mkdir()
        (chart / "Chart.yaml").write_text("name: aidp\n")
        (chart / "values-amdgaming.yaml").write_text("ui: {}\n")

        calls: dict = {"reconcile": 0, "validate": [], "endpoints": [], "helm": {}}
        monkeypatch.setattr(dep, "_aidp_helm_chart_path", lambda: chart)
        monkeypatch.setattr(dep, "_ensure_argo_crds", lambda c: None)
        monkeypatch.setattr(
            dep, "_reconcile_cluster_ip_pins", lambda ns: calls.__setitem__("reconcile", calls["reconcile"] + 1)
        )
        monkeypatch.setattr(reg, "detect_pin_base", lambda: base)
        monkeypatch.setattr(reg, "validate_pins", lambda ns, pins: calls["validate"].append((ns, dict(pins))))
        monkeypatch.setattr("sddc.tools.appliance_identity.recovery_admin_password", lambda: "PW-GB10")
        monkeypatch.setattr(aidp_core, "ensure_ui_token", lambda: "TOK-AMD")
        monkeypatch.setattr(
            aidp_core, "write_endpoints_env", lambda b: calls["endpoints"].append(b) or Path("/etc/aidp/endpoints.env")
        )

        def fake_helm(release, chart_path, namespace, values_file, wait_timeout, extra_args=None):
            calls["helm"] = {"values_file": values_file, "extra_args": extra_args}
            return True, "ok"

        monkeypatch.setattr(dep, "_helm_install_chart", fake_helm)
        monkeypatch.setattr(
            dep.subprocess,
            "run",
            lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="aidp-minio=0 aidp-ui=0 ", stderr=""),
        )
        dep._deploy_aidp(60, profile)
        return calls

    def test_gb10_uses_appliance_password_and_no_overlay(self, monkeypatch, tmp_path) -> None:
        calls = self._run(monkeypatch, tmp_path, "gb10", "10.96.0")
        assert calls["helm"]["values_file"] is None
        assert calls["helm"]["extra_args"] == ["--set", "ui.token=PW-GB10"]
        assert calls["reconcile"] == 1  # gb10 self-heals drifted pins
        assert calls["validate"][0][1]["aidp-minio"] == ("10.96.0.40", 9000)
        assert calls["endpoints"] == ["10.96.0"]

    def test_amd_uses_secret_token_and_overlay(self, monkeypatch, tmp_path) -> None:
        calls = self._run(monkeypatch, tmp_path, "amd", "10.43.0")
        assert calls["helm"]["values_file"].endswith("values-amdgaming.yaml")
        assert calls["helm"]["extra_args"] == ["--set", "ui.token=TOK-AMD"]
        assert calls["reconcile"] == 0  # amd must NOT run the gb10 static-pin reconcile
        assert calls["validate"][0][1]["aidp-minio"] == ("10.43.0.40", 9000)
        assert calls["endpoints"] == ["10.43.0"]


# ---------------------------------------------------------------------------
# Change 5: preflight / arch profile exposes amd, keeps cloud as a legacy alias
# ---------------------------------------------------------------------------


class TestPreflightProfiles:
    def test_amd_accepts_x86(self, monkeypatch) -> None:
        from sddc.commands.k3s._checks import _check_arch_profile

        monkeypatch.setattr("subprocess.run", lambda *a, **k: MagicMock(stdout="x86_64\n", returncode=0))
        assert _check_arch_profile("amd")[0] is True
        assert _check_arch_profile("cloud")[0] is True  # legacy alias

    def test_gb10_rejects_x86(self, monkeypatch) -> None:
        from sddc.commands.k3s._checks import _check_arch_profile

        monkeypatch.setattr("subprocess.run", lambda *a, **k: MagicMock(stdout="x86_64\n", returncode=0))
        assert _check_arch_profile("gb10")[0] is False

    def test_preflight_choice_rejects_unknown(self) -> None:
        result = CliRunner().invoke(cli, ["k3s", "preflight", "--profile", "bogus"])
        assert result.exit_code != 0
        assert "amd" in result.output or "Invalid value" in result.output


# ---------------------------------------------------------------------------
# Change 6: GPU pause/resume state machine
# ---------------------------------------------------------------------------


def _patch_core(monkeypatch, **overrides):
    """Patch aidp gpu._core primitives; return the module for further tweaks."""
    from sddc.commands.aidp import gpu

    for name, value in overrides.items():
        monkeypatch.setattr(gpu._core, name, value)
    return gpu


class TestGpuResume:
    def test_lease_before_marker_before_scale(self, monkeypatch) -> None:
        order: list = []
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus", "aidp-vllm-embed"],
            deployment_spec_replicas=lambda name: 0,
            splat_trainer_running=lambda: False,
            broker_acquire=lambda holder="aidp": (order.append("lease"), (True, "aidp"))[1],
            vram_free_mib=lambda: 11000,
            set_marker=lambda: (order.append("marker"), (True, ""))[1],
            read_pre_pause_replicas=lambda name: None,
            scale_deployment=lambda name, n: (order.append(("scale", name, n)), (True, ""))[1],
            gpu_cronworkflow_names=lambda: [],
        )
        gpu.resume_flow()
        assert order[0] == "lease"
        assert order[1] == "marker"
        assert order[2][0] == "scale" and order[2][2] == 1  # default 1 when no annotation

    def test_refuses_when_lease_held(self, monkeypatch) -> None:
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 0,
            splat_trainer_running=lambda: False,
            broker_acquire=lambda holder="aidp": (False, "splatfarm"),
        )
        with pytest.raises(SddcError) as e:
            gpu.resume_flow()
        assert "splatfarm" in str(e.value)

    def test_refuses_when_splat_running(self, monkeypatch) -> None:
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 0,
            splat_trainer_running=lambda: True,
        )
        with pytest.raises(SddcError) as e:
            gpu.resume_flow()
        assert "splat" in str(e.value).lower()

    def test_rolls_back_on_partial_failure(self, monkeypatch) -> None:
        events: list = []

        def scale(name, n):
            events.append(("scale", name, n))
            if name == "aidp-vllm-embed" and n == 1:
                return False, "boom"
            return True, ""

        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus", "aidp-vllm-embed"],
            deployment_spec_replicas=lambda name: 0,
            splat_trainer_running=lambda: False,
            broker_acquire=lambda holder="aidp": (True, "aidp"),
            vram_free_mib=lambda: 11000,
            set_marker=lambda: (True, ""),
            read_pre_pause_replicas=lambda name: None,
            scale_deployment=scale,
            gpu_cronworkflow_names=lambda: [],
            clear_marker=lambda: events.append("clear_marker") or (True, ""),
            broker_release=lambda holder="aidp": events.append("release"),
        )
        with pytest.raises(SddcError):
            gpu.resume_flow()
        # Rolled back to paused: both scaled to 0, marker cleared, lease released.
        assert ("scale", "aidp-milvus", 0) in events
        assert ("scale", "aidp-vllm-embed", 0) in events
        assert "clear_marker" in events
        assert "release" in events

    def test_vram_gate_blocks_and_releases(self, monkeypatch) -> None:
        events: list = []
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 0,
            splat_trainer_running=lambda: False,
            broker_acquire=lambda holder="aidp": (True, "aidp"),
            vram_free_mib=lambda: 500,  # below the 9000 floor
            set_marker=lambda: (events.append("marker"), (True, ""))[1],
            scale_deployment=lambda name, n: events.append(("scale", name, n)) or (True, ""),
            clear_marker=lambda: events.append("clear_marker") or (True, ""),
            broker_release=lambda holder="aidp": events.append("release"),
        )
        with pytest.raises(SddcError):
            gpu.resume_flow()
        assert "marker" not in events  # gated before the marker was ever set
        assert "release" in events

    def test_idempotent_when_already_resumed(self, monkeypatch) -> None:
        events: list = []
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: True,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 1,
            broker_acquire=lambda holder="aidp": events.append("lease") or (True, "aidp"),
        )
        gpu.resume_flow()
        assert "lease" not in events


class TestGpuPause:
    def test_scales_drains_and_releases_in_order(self, monkeypatch) -> None:
        events: list = []
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: True,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 2,
            gpu_cronworkflow_names=lambda: ["aidp-nightly"],
            set_cronworkflow_suspend=lambda name, s: (events.append(("suspend", name, s)), (True, ""))[1],
            running_gpu_workflow_names=lambda: [],
            annotate_pre_pause_replicas=lambda name, n: events.append(("annotate", name, n)) or True,
            scale_deployment=lambda name, n: (events.append(("scale", name, n)), (True, ""))[1],
            gpu_pod_names=lambda: [],
            gpu_compute_pids=lambda: [],
            clear_marker=lambda: events.append("clear_marker") or (True, ""),
            broker_release=lambda holder="aidp": events.append("release"),
        )
        gpu.pause_flow()
        assert ("suspend", "aidp-nightly", True) in events
        assert ("annotate", "aidp-milvus", 2) in events  # records replicas before scaling
        assert ("scale", "aidp-milvus", 0) in events
        # marker cleared (d) strictly before the lease is released (e).
        assert events.index("clear_marker") < events.index("release")

    def test_idempotent_when_already_paused(self, monkeypatch) -> None:
        events: list = []
        gpu = _patch_core(
            monkeypatch,
            marker_present=lambda: False,
            gpu_deployment_names=lambda: ["aidp-milvus"],
            deployment_spec_replicas=lambda name: 0,
            scale_deployment=lambda name, n: events.append("scale") or (True, ""),
            broker_release=lambda holder="aidp": events.append("release"),
        )
        gpu.pause_flow()
        assert "scale" not in events  # nothing scaled when already paused
        assert "release" in events  # lease left clean


# ---------------------------------------------------------------------------
# Change 6: host install idempotency
# ---------------------------------------------------------------------------


class TestHostInstallIdempotent:
    def test_second_run_all_ok(self, monkeypatch) -> None:
        from sddc.commands.aidp import host

        monkeypatch.setattr(host, "_ensure_dir", lambda *a, **k: False)
        monkeypatch.setattr(host, "_write_root_file", lambda *a, **k: False)
        monkeypatch.setattr(host, "_installed_nvidia_driver_pkgs", lambda: [])

        def fake_sudo(*args, stdin=None, timeout=60):
            a = list(args)
            if a[:2] == ["systemctl", "is-active"]:
                return (0, "inactive" if "podman" in a[2] else "active")
            if a[:2] == ["systemctl", "is-enabled"]:
                return (0, "disabled" if "podman" in a[2] else "enabled")
            return (0, "")

        monkeypatch.setattr(host, "_sudo", fake_sudo)
        # cert step probes `sudo test -f` (present) and the apt/dpkg subprocesses.
        monkeypatch.setattr(host.subprocess, "run", lambda *a, **k: MagicMock(returncode=0, stdout="", stderr=""))

        result = CliRunner().invoke(cli, ["aidp", "host", "install"])
        assert result.exit_code == 0, result.output
        assert "[changed]" not in result.output
        assert "already converged" in result.output


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class TestAidpCli:
    def test_group_registered(self) -> None:
        result = CliRunner().invoke(cli, ["aidp", "--help"])
        assert result.exit_code == 0
        for sub in ("up", "down", "gpu", "host", "doctor", "probe", "token"):
            assert sub in result.output

    def test_token_missing_secret_message(self, monkeypatch) -> None:
        from sddc.commands.aidp import _core

        monkeypatch.setattr(_core, "read_ui_token", lambda: None)
        result = CliRunner().invoke(cli, ["aidp", "token"])
        assert result.exit_code != 0
        assert "appliance password" in result.output


def test_marker_helpers_return_true_on_sudo_success(monkeypatch) -> None:
    # Regression: _sudo returns (rc, out); rc 0 means success and must map to
    # ok=True, not be handed to callers as a falsy rc.
    from sddc.commands.aidp import _core

    monkeypatch.setattr(_core, "_sudo", lambda *a: (0, ""))
    assert _core.set_marker() == (True, "")
    assert _core.clear_marker() == (True, "")
    monkeypatch.setattr(_core, "_sudo", lambda *a: (1, "boom"))
    assert _core.set_marker()[0] is False
    assert _core.clear_marker()[0] is False
