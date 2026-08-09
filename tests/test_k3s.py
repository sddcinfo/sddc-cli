"""Tests for sddc k3s CLI commands and helpers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.cli import cli
from sddc.commands.k3s import registry, validate
from sddc.commands.k3s._core import (
    K3S_RELEASE,
    _check_arch,
    _check_command,
    _check_cuda,
    _check_disk_space,
    _check_nvidia_driver,
    _check_ram,
    _insert_namespace,
    _setup_operator_kubeconfig,
)
from sddc.commands.k3s.scenarios import ALL_SCENARIOS

# ---------------------------------------------------------------------------
# Preflight check tests
# ---------------------------------------------------------------------------


class TestCheckNvidiaDriver:
    def test_returns_tuple(self) -> None:
        ok, detail = _check_nvidia_driver()
        assert isinstance(ok, bool)
        assert isinstance(detail, str)

    def test_returns_driver_version_in_detail(self) -> None:
        ok, detail = _check_nvidia_driver()
        if ok:
            # Should contain version number.
            assert any(c.isdigit() for c in detail)

    def test_handles_missing_nvidia_smi(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError()
            ok, detail = _check_nvidia_driver()
            assert ok is False
            assert "not found" in detail.lower() or "error" in detail.lower()


class TestCheckArch:
    def test_returns_tuple(self) -> None:
        ok, detail = _check_arch()
        assert isinstance(ok, bool)
        assert isinstance(detail, str)

    def test_detects_aarch64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="aarch64\n", returncode=0)
            ok, detail = _check_arch()
            assert ok is True
            assert detail == "aarch64"

    def test_detects_x86_64(self) -> None:
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout="x86_64\n", returncode=0)
            ok, detail = _check_arch()
            assert ok is False
            assert "x86_64" in detail


class TestCheckCommand:
    def test_found(self) -> None:
        ok, detail = _check_command("python3")
        assert ok is True
        assert "python3" in detail

    def test_not_found(self) -> None:
        ok, detail = _check_command("this_command_does_not_exist_xyz")
        assert ok is False
        assert "not found" in detail


class TestMaskLegacyContainerRuntimes:
    """k3s-only invariant: mask the standalone docker/containerd daemons."""

    @staticmethod
    def _router(*, enabled: str, present: bool):
        """Build a subprocess.run side_effect keyed on the systemctl subcommand."""
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(argv)
            if "is-enabled" in argv:
                return MagicMock(stdout=enabled, returncode=0)
            if "cat" in argv:
                return MagicMock(stdout="", returncode=0 if present else 1)
            return MagicMock(stdout="", returncode=0)

        return fake_run, calls

    def test_masks_present_enabled_units(self) -> None:
        from sddc.commands.k3s._core import mask_legacy_container_runtimes

        fake_run, calls = self._router(enabled="enabled", present=True)
        with patch("sddc.commands.k3s._core.subprocess.run", side_effect=fake_run):
            changed = mask_legacy_container_runtimes()
        assert changed is True
        # Every legacy unit got both `disable --now` and `mask`.
        joined = [" ".join(c) for c in calls]
        assert any("disable --now docker.service" in j for j in joined)
        assert any("mask docker.service" in j for j in joined)
        assert any("mask containerd.service" in j for j in joined)

    def test_skips_already_masked(self) -> None:
        from sddc.commands.k3s._core import mask_legacy_container_runtimes

        fake_run, calls = self._router(enabled="masked", present=True)
        with patch("sddc.commands.k3s._core.subprocess.run", side_effect=fake_run):
            changed = mask_legacy_container_runtimes()
        assert changed is False
        assert not any("mask " in " ".join(c) for c in calls)

    def test_skips_absent_units(self) -> None:
        from sddc.commands.k3s._core import mask_legacy_container_runtimes

        # `systemctl cat` returns non-zero → unit never installed → nothing to do.
        fake_run, calls = self._router(enabled="not-found", present=False)
        with patch("sddc.commands.k3s._core.subprocess.run", side_effect=fake_run):
            changed = mask_legacy_container_runtimes()
        assert changed is False
        assert not any("mask " in " ".join(c) for c in calls)


class TestCheckDiskSpace:
    def test_returns_tuple(self) -> None:
        ok, detail = _check_disk_space("/")
        assert isinstance(ok, bool)
        assert isinstance(detail, str)

    def test_root_has_space(self) -> None:
        ok, detail = _check_disk_space("/", 1)
        assert ok is True, detail


class TestCheckRam:
    def test_returns_tuple(self) -> None:
        ok, detail = _check_ram()
        assert isinstance(ok, bool)
        assert isinstance(detail, str)

    @pytest.mark.skipif(
        not Path("/proc/meminfo").exists(),
        reason="_check_ram reads /proc/meminfo (Linux-only); on a box without it the "
        "detail is an explanatory error string, not a GB figure.",
    )
    def test_has_gb_in_detail(self) -> None:
        ok, detail = _check_ram()
        assert "GB" in detail or "gb" in detail


class TestCheckCuda:
    def test_returns_tuple(self) -> None:
        ok, detail = _check_cuda()
        assert isinstance(ok, bool)
        assert isinstance(detail, str)


# ---------------------------------------------------------------------------
# Namespace insertion tests
# ---------------------------------------------------------------------------


class TestInsertNamespace:
    def test_inserts_after_verb(self) -> None:
        cmd = ["get", "pods"]
        _insert_namespace(cmd, "default")
        assert cmd == ["get", "-n", "default", "pods"]

    def test_skips_if_already_has_n(self) -> None:
        cmd = ["get", "-n", "foo", "pods"]
        _insert_namespace(cmd, "bar")
        assert cmd == ["get", "-n", "foo", "pods"]

    def test_skips_if_already_has_namespace(self) -> None:
        cmd = ["get", "--namespace", "foo", "pods"]
        _insert_namespace(cmd, "bar")
        assert cmd == ["get", "--namespace", "foo", "pods"]

    def test_inserts_for_set_env(self) -> None:
        cmd = ["set", "env", "deployment/foo", "X=1"]
        _insert_namespace(cmd, "ns")
        assert cmd == ["set", "-n", "ns", "env", "deployment/foo", "X=1"]


# ---------------------------------------------------------------------------
# Static ClusterIP pin registry
# ---------------------------------------------------------------------------


# The appliance-wide contract table, restated verbatim: a drive-by edit to
# registry.py must show up as a failing diff HERE, not just in a chart.
_EXPECTED_PINS = {
    ("meeting-scribe", "meeting-scribe-pyannote"): ("10.96.0.21", 8001),
    ("meeting-scribe", "meeting-scribe-tts"): ("10.96.0.22", 8002),
    ("meeting-scribe", "meeting-scribe-vllm-asr"): ("10.96.0.23", 8003),
    ("meeting-scribe", "meeting-scribe-tts-trial"): ("10.96.0.29", 8012),
    ("autosre", "autosre-vllm-local"): ("10.96.0.30", 8010),
    ("autosre", "autosre-proxy"): ("10.96.0.31", 8011),
    ("autosre", "autosre-codex-proxy"): ("10.96.0.32", 8012),
    ("autosre", "autosre-browser"): ("10.96.0.33", 3010),
    ("autosre", "autosre-dropbox"): ("10.96.0.34", 8443),
    ("aidp", "aidp-minio"): ("10.96.0.40", 9000),
    ("aidp", "aidp-postgres"): ("10.96.0.41", 5432),
    ("aidp", "aidp-lakekeeper"): ("10.96.0.42", 8181),
    ("aidp", "aidp-trino"): ("10.96.0.43", 8080),
    ("aidp", "aidp-elasticsearch"): ("10.96.0.44", 9200),
    ("aidp", "aidp-milvus"): ("10.96.0.45", 19530),
    ("aidp", "aidp-argo-server"): ("10.96.0.46", 2746),
    ("aidp", "aidp-vllm-embed"): ("10.96.0.47", 8020),
    ("aidp", "aidp-ui"): ("10.96.0.48", 4322),
    ("aidp", "aidp-mcp-trino"): ("10.96.0.49", 9095),
    ("aidp", "aidp-mcp-es"): ("10.96.0.50", 9096),
    ("aidp", "aidp-visual-embed"): ("10.96.0.51", 8030),
}


class TestRegistry:
    def test_matches_the_appliance_contract_table(self) -> None:
        assert registry.REGISTRY == _EXPECTED_PINS

    def test_ips_are_unique(self) -> None:
        ips = [ip for ip, _ in registry.REGISTRY.values()]
        assert len(ips) == len(set(ips)), f"duplicate pinned IPs: {ips}"

    def test_ips_live_in_the_lower_band(self) -> None:
        import ipaddress

        band = ipaddress.ip_network("10.96.0.0/24")
        for (ns, svc), (ip, _port) in registry.REGISTRY.items():
            assert ipaddress.ip_address(ip) in band, f"{ns}/{svc}: {ip} outside {band}"

    def test_reserved_cluster_addresses_never_pinned(self) -> None:
        reserved = {"10.96.0.1", "10.96.0.10"}  # kubernetes, kube-dns
        for (ns, svc), (ip, _port) in registry.REGISTRY.items():
            assert ip not in reserved, f"{ns}/{svc} pins reserved address {ip}"

    def test_url_helpers_match_the_table(self) -> None:
        assert registry.SCRIBE_ASR_URL == "http://10.96.0.23:8003"
        assert registry.SCRIBE_TTS_URL == "http://10.96.0.22:8002"
        assert registry.SCRIBE_DIARIZE_URL == "http://10.96.0.21:8001"
        assert registry.SCRIBE_TTS_TRIAL_URL == "http://10.96.0.29:8012"
        assert registry.AUTOSRE_VLLM_URL == "http://10.96.0.30:8010"
        assert registry.AUTOSRE_PROXY_URL == "http://10.96.0.31:8011"
        assert registry.AUTOSRE_CODEX_PROXY_URL == "http://10.96.0.32:8012"
        assert registry.AUTOSRE_BROWSER_URL == "http://10.96.0.33:3010"
        assert registry.AUTOSRE_DROPBOX_URL == "https://10.96.0.34:8443"

    def test_pins_for_namespace(self) -> None:
        scribe = registry.pins_for_namespace("meeting-scribe")
        assert set(scribe) == {
            "meeting-scribe-pyannote",
            "meeting-scribe-tts",
            "meeting-scribe-vllm-asr",
            "meeting-scribe-tts-trial",
        }


# ---------------------------------------------------------------------------
# validate phase 6: ClusterIP pin registry enforcement
# ---------------------------------------------------------------------------


class TestPhaseCutover:
    """Phase 6 asserts live ClusterIPs == registry pins + endpoint health."""

    @staticmethod
    def _live(name: str, namespace: str) -> str:
        return registry.pinned_ip(namespace, name)

    def test_passes_when_pins_and_health_match(self) -> None:
        with (
            patch("sddc.commands.k3s.validate._helm_release_values", return_value={}),
            patch("sddc.commands.k3s.validate._get_service_clusterip", side_effect=self._live),
            patch("sddc.commands.k3s.validate._http_ok", return_value=(True, "HTTP 200")) as health,
            patch(
                "sddc.commands.k3s.validate._aidp_ready_deployments",
                return_value={"aidp-trino"},
            ),
        ):
            ok, detail = validate._phase_cutover()
        assert ok, detail
        # meeting-scribe asr/tts + 5 autosre + 11 aidp services (release values
        # = {} makes every release read as installed). Health-checked: asr,
        # tts, vllm, proxy, codex-proxy, plus aidp-trino (the only aidp
        # Deployment faked as ready; dormant aidp services assert pin only).
        assert "18 pinned Services" in detail
        assert health.call_count == 6

    def test_fails_on_pin_mismatch(self) -> None:
        def drifted(name: str, namespace: str) -> str:
            if name == f"{K3S_RELEASE}-vllm-asr":
                return "10.103.144.110"
            return self._live(name, namespace)

        with (
            patch("sddc.commands.k3s.validate._helm_release_values", return_value=None),
            patch("sddc.commands.k3s.validate._get_service_clusterip", side_effect=drifted),
            patch("sddc.commands.k3s.validate._http_ok", return_value=(True, "HTTP 200")),
        ):
            ok, detail = validate._phase_cutover()
        assert not ok
        assert "10.103.144.110" in detail
        assert "10.96.0.23" in detail

    def test_optional_services_follow_helm_values(self) -> None:
        def values(release: str, namespace: str) -> dict | None:
            if release == K3S_RELEASE:
                return {"pyannote": {"enabled": True}, "ttsTrial": {"enabled": True}}
            return None  # autosre release absent

        with (
            patch("sddc.commands.k3s.validate._helm_release_values", side_effect=values),
            patch("sddc.commands.k3s.validate._get_service_clusterip", side_effect=self._live),
            patch("sddc.commands.k3s.validate._http_ok", return_value=(True, "HTTP 200")) as health,
        ):
            ok, detail = validate._phase_cutover()
        assert ok, detail
        # asr + tts + pyannote + tts-trial, no autosre pins.
        assert "4 pinned Services" in detail
        # tts-trial has no host-dialable health URL: only asr/tts/pyannote.
        assert health.call_count == 3

    def test_fails_on_unhealthy_endpoint(self) -> None:
        with (
            patch("sddc.commands.k3s.validate._helm_release_values", return_value=None),
            patch("sddc.commands.k3s.validate._get_service_clusterip", side_effect=self._live),
            patch("sddc.commands.k3s.validate._http_ok", return_value=(False, "HTTP 503")),
        ):
            ok, detail = validate._phase_cutover()
        assert not ok
        assert "HTTP 503" in detail


# ---------------------------------------------------------------------------
# validate phase 8: pristine host config (no mirrored backend URLs)
# ---------------------------------------------------------------------------


class TestPhasePristineConfig:
    def _run(self, tmp_path: Path, env_text: str | None, runtime: dict | None) -> tuple[bool, str]:
        ms_root = tmp_path / "ms"
        ms_root.mkdir(exist_ok=True)
        if env_text is not None:
            (ms_root / ".env").write_text(env_text)
        rc_path = tmp_path / "runtime-config.json"
        if runtime is not None:
            import json

            rc_path.write_text(json.dumps(runtime))
        with (
            patch("sddc.commands.k3s.validate._meeting_scribe_root", return_value=ms_root),
            patch("sddc.commands.k3s.validate._runtime_config_path", return_value=rc_path),
        ):
            return validate._phase_pristine_config()

    def test_clean_box_passes(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, "SCRIBE_PROFILE=gb10\n", None)
        assert ok, detail

    def test_missing_env_and_runtime_config_pass(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, None, None)
        assert ok, detail

    def test_deprecated_env_key_fails_regardless_of_value(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, "SCRIBE_ASR_VLLM_URL=http://10.96.0.23:8003\n", None)
        assert not ok
        assert "SCRIBE_ASR_VLLM_URL" in detail

    def test_manual_override_urls_stay_allowed(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, "SCRIBE_CUSTOM_VLLM_URL=http://example:9999\n", None)
        assert ok, detail

    def test_persisted_runtime_url_knob_fails(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, "SCRIBE_PROFILE=gb10\n", {"translate_url": "http://10.96.0.30:8010"})
        assert not ok
        assert "translate_url" in detail

    def test_non_url_runtime_knobs_pass(self, tmp_path: Path) -> None:
        ok, detail = self._run(tmp_path, None, {"diarize_enabled": True, "debug_audio_timing": False})
        assert ok, detail


# ---------------------------------------------------------------------------
# deploy: pin self-heal + collision guard
# ---------------------------------------------------------------------------


class TestReconcileClusterIpPins:
    @staticmethod
    def _svc_list(items: list[tuple[str, str, str]]) -> str:
        import json

        return json.dumps(
            {
                "items": [
                    {"metadata": {"namespace": ns, "name": name}, "spec": {"clusterIP": ip}} for ns, name, ip in items
                ]
            }
        )

    def test_collision_names_the_offender(self) -> None:
        from sddc.commands.k3s.deploy import _reconcile_cluster_ip_pins
        from sddc.output import SddcError

        listing = self._svc_list([("other-ns", "interloper", "10.96.0.22")])
        with patch(
            "sddc.commands.k3s.deploy.subprocess.run",
            return_value=MagicMock(returncode=0, stdout=listing, stderr=""),
        ):
            try:
                _reconcile_cluster_ip_pins("meeting-scribe")
                raise AssertionError("expected SddcError on a pin collision")
            except SddcError as e:
                assert "other-ns/interloper" in str(e)
                assert "10.96.0.22" in str(e)

    def test_drifted_own_service_is_deleted(self) -> None:
        from sddc.commands.k3s.deploy import _reconcile_cluster_ip_pins

        listing = self._svc_list([("meeting-scribe", "meeting-scribe-tts", "10.103.99.99")])
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            if "delete" in argv:
                return MagicMock(returncode=0, stdout="", stderr="")
            return MagicMock(returncode=0, stdout=listing, stderr="")

        with patch("sddc.commands.k3s.deploy.subprocess.run", side_effect=fake_run):
            _reconcile_cluster_ip_pins("meeting-scribe")
        deletes = [c for c in calls if "delete" in c]
        assert len(deletes) == 1
        assert "meeting-scribe-tts" in deletes[0]

    def test_compliant_services_left_alone(self) -> None:
        from sddc.commands.k3s.deploy import _reconcile_cluster_ip_pins

        listing = self._svc_list([("meeting-scribe", "meeting-scribe-tts", "10.96.0.22")])
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout=listing, stderr="")

        with patch("sddc.commands.k3s.deploy.subprocess.run", side_effect=fake_run):
            _reconcile_cluster_ip_pins("meeting-scribe")
        assert not any("delete" in c for c in calls)


# ---------------------------------------------------------------------------
# scenarios: the dns-missing re-apply must carry the pin
# ---------------------------------------------------------------------------


def test_cleanup_dns_missing_reapplies_the_pinned_clusterip() -> None:
    from sddc.commands.k3s.scenarios import broken_network

    captured: dict = {}

    def fake_kubectl(args, namespace=None, input_data=None):
        captured["payload"] = input_data
        return True, ""

    with patch("sddc.commands.k3s.scenarios.broken_network._run_kubectl_json", side_effect=fake_kubectl):
        broken_network.cleanup_dns_missing()
    assert captured["payload"]["spec"]["clusterIP"] == "10.96.0.22"


# ---------------------------------------------------------------------------
# Scenario tests
# ---------------------------------------------------------------------------


class TestScenarios:
    def test_all_scenarios_have_required_keys(self) -> None:
        required_keys = {"symptoms", "playbook", "inject", "cleanup"}
        for name, info in ALL_SCENARIOS.items():
            assert required_keys.issubset(info.keys()), f"{name} missing keys: {required_keys - info.keys()}"

    def test_scenario_names_are_unique(self) -> None:
        names = list(ALL_SCENARIOS.keys())
        assert len(names) == len(set(names)), f"duplicate scenario names: {[n for n in names if names.count(n) > 1]}"

    def test_scenario_count(self) -> None:
        assert len(ALL_SCENARIOS) >= 12, f"expected >=12 scenarios, got {len(ALL_SCENARIOS)}"

    def test_scenario_symptoms_are_nonempty(self) -> None:
        for name, info in ALL_SCENARIOS.items():
            assert info["symptoms"].strip(), f"{name} has empty symptoms"

    def test_scenario_playbook_is_nonempty(self) -> None:
        for name, info in ALL_SCENARIOS.items():
            assert info["playbook"].strip(), f"{name} has empty playbook"

    def test_scenario_inject_is_callable(self) -> None:
        for name, info in ALL_SCENARIOS.items():
            assert callable(info["inject"]), f"{name}.inject is not callable"

    def test_scenario_cleanup_is_callable(self) -> None:
        for name, info in ALL_SCENARIOS.items():
            assert callable(info["cleanup"]), f"{name}.cleanup is not callable"


# ---------------------------------------------------------------------------
# CLI command tests (via CliRunner)
# ---------------------------------------------------------------------------


class TestK3sCli:
    def test_k3s_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "--help"])
        assert result.exit_code == 0, result.output
        assert "Usage:" in result.output

    def test_k3s_preflight_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "preflight", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_install_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "install", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_import_images_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "import-images", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_deploy_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "deploy", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_enable_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "enable", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_disable_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "disable", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_status_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "status", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_demo_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "demo", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_bootstrap_help(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "bootstrap", "--help"])
        assert result.exit_code == 0, result.output

    def test_k3s_demo_no_args_shows_scenarios(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "demo"])
        assert result.exit_code == 0, result.output
        # Should list scenario names.
        assert "asr-oom" in result.output or "Available" in result.output

    def test_k3s_demo_unknown_scenario(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "demo", "nonexistent-scenario"])
        assert result.exit_code != 0

    def test_k3s_preflight_runs(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "preflight"])
        # May pass or fail depending on actual GB10 state.
        # We just check it doesn't crash.
        assert result.exit_code in (0, 1), f"unexpected exit: {result.exit_code}\n{result.output}"

    def test_k3s_status_runs(self) -> None:
        runner = CliRunner()
        result = runner.invoke(cli, ["k3s", "status"])
        # May fail if k3s not installed, but should not crash.
        assert result.exit_code in (0, 1), f"unexpected exit: {result.exit_code}\n{result.output}"


# ---------------------------------------------------------------------------
# Idempotency tests
# ---------------------------------------------------------------------------


class TestIdempotency:
    def test_check_command_is_deterministic(self) -> None:
        ok1, _ = _check_command("python3")
        ok2, _ = _check_command("python3")
        assert ok1 == ok2

    def test_check_arch_is_deterministic(self) -> None:
        ok1, _ = _check_arch()
        ok2, _ = _check_arch()
        assert ok1 == ok2


# ---------------------------------------------------------------------------
# Operator kubeconfig (kubectl/helm without sudo)
# ---------------------------------------------------------------------------


class TestSetupOperatorKubeconfig:
    """`_setup_operator_kubeconfig` makes the k3s kubeconfig group-readable and
    points ~/.kube/config at the live file via a symlink - so the operator runs
    kubectl/helm without sudo in EVERY context (no per-user copy, no shell env)."""

    def test_root_is_noop(self) -> None:
        ok, detail = _setup_operator_kubeconfig("root")
        assert ok
        assert "root" in detail

    def test_unknown_user_fails_cleanly(self) -> None:
        with patch("sddc.commands.k3s._kubeconfig.pwd.getpwnam", side_effect=KeyError):
            ok, detail = _setup_operator_kubeconfig("nobody-xyz")
        assert not ok
        assert "unknown operator" in detail

    def test_missing_kubeconfig_fails_cleanly(self, tmp_path: Path) -> None:
        fake_pw = MagicMock(pw_dir=str(tmp_path))
        with (
            patch("sddc.commands.k3s._kubeconfig.pwd.getpwnam", return_value=fake_pw),
            patch(
                "sddc.commands.k3s._kubeconfig._k3s_kubeconfig",
                return_value=tmp_path / "nonexistent.yaml",
            ),
        ):
            ok, detail = _setup_operator_kubeconfig("delladmin")
        assert not ok
        assert "not found" in detail

    def test_group_reads_and_symlinks_not_copies(self, tmp_path: Path) -> None:
        src = tmp_path / "k3s.yaml"
        src.write_text("kubeconfig\n")
        fake_pw = MagicMock(pw_dir=str(tmp_path / "home"))
        calls: list[list[str]] = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("sddc.commands.k3s._kubeconfig.pwd.getpwnam", return_value=fake_pw),
            patch("sddc.commands.k3s._kubeconfig._k3s_kubeconfig", return_value=src),
            patch("subprocess.run", side_effect=fake_run),
        ):
            ok, detail = _setup_operator_kubeconfig("delladmin")

        assert ok, detail
        # k3s.yaml itself is made group-readable (the live file, no copy)
        assert ["sudo", "chgrp", "sudo", str(src)] in calls
        assert ["sudo", "chmod", "0640", str(src)] in calls
        # ~/.kube/config is a SYMLINK to the live file (ln -sfn), created as the operator
        ln = [c for c in calls if "ln" in c]
        assert ln, "expected an ln -sfn call"
        assert ln[0][:3] == ["sudo", "-u", "delladmin"]
        assert "-sfn" in ln[0] and str(src) in ln[0]
        # NOT a per-user copy of the secret (no `install` of a 0600 file)
        assert not any("install" in c and "0600" in c for c in calls)


def test_k3s_config_persists_group_readable_kubeconfig() -> None:
    """The managed k3s config carries write-kubeconfig-{mode,group} so the
    group-readable kubeconfig survives k3s restarts (k3s otherwise rewrites
    k3s.yaml to root:root 0600 on every restart)."""
    from sddc.commands.k3s._core import _K3S_CONFIG_YAML

    assert 'write-kubeconfig-mode: "0640"' in _K3S_CONFIG_YAML
    assert 'write-kubeconfig-group: "sudo"' in _K3S_CONFIG_YAML


def test_k3s_config_pins_node_ip_to_ap_gateway() -> None:
    """node-ip is pinned to the always-on AP gateway so k3s does not crash-loop
    ("no default routes found") waiting for the Wi-Fi STA uplink at boot."""
    from sddc.commands.k3s._core import _K3S_CONFIG_YAML

    assert 'node-ip: "10.42.0.1"' in _K3S_CONFIG_YAML


def test_k3s_config_preserves_pinned_node_name(monkeypatch) -> None:
    """A per-box node-name pin already on disk is carried forward by the config
    builder so reconcile does not strip it (which would orphan the node and
    force a full pod reschedule + model reload); a fresh box with no pin gets
    the base template unchanged."""
    from sddc.commands.k3s import _config

    pins = {"node-name:": 'node-name: "meeting-scribe-c772"'}
    monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: pins.get(prefix))
    monkeypatch.setattr(_config, "_detect_ap_iface", lambda: None)
    cfg = _config._build_k3s_config()
    assert 'node-ip: "10.42.0.1"' in cfg
    assert cfg.rstrip().endswith('node-name: "meeting-scribe-c772"')

    monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: None)
    assert "node-name:" not in _config._build_k3s_config()


def test_k3s_config_pins_flannel_iface(monkeypatch) -> None:
    """flannel does its own default-route interface detection (node-ip does not
    cover it), so a box with no WAN at boot crash-loops k3s until a route
    appears (2026-07-10: 252 restarts / 44 min). The config builder pins
    flannel-iface to the interface owning the AP IP, live-detected first, else
    carried forward from disk, else omitted."""
    from sddc.commands.k3s import _config

    monkeypatch.setattr(_config, "_detect_ap_iface", lambda: "wlP9s9")
    monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: None)
    assert 'flannel-iface: "wlP9s9"' in _config._build_k3s_config()

    monkeypatch.setattr(_config, "_detect_ap_iface", lambda: None)
    pins = {"flannel-iface:": 'flannel-iface: "wlanX"'}
    monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: pins.get(prefix))
    assert 'flannel-iface: "wlanX"' in _config._build_k3s_config()

    monkeypatch.setattr(_config, "_read_pinned_line", lambda prefix: None)
    assert "flannel-iface:" not in _config._build_k3s_config()
