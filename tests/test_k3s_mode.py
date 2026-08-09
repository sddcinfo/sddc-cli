"""Tests for `sddc k3s mode` - GB10 GPU mode switching (coder/dedicated/imagegen/splat/aidp)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

import sddc.cli  # noqa: F401
from sddc.cli import cli
from sddc.commands.k3s import mode as mode_mod
from sddc.output import SddcError


def _fake_snap() -> dict:
    """A deploy snapshot with every release present (count > 0), so `_mode_deployed`
    reports deployed=True without a real cluster. `_mode_model` reads `deployed`
    from `_mode_deployed(_deploy_snapshot())`, and `_deploy_snapshot`'s kubectl call
    returns an empty snapshot on a CI runner (no cluster), which made these model
    tests non-hermetic (deployed=False on GitHub, True on the box)."""
    snap = {rel: {"spec": 0, "ready": 0, "count": 1} for rel, _ in mode_mod._RELEASES}
    snap["vllm_util"] = None
    return snap


# The real function, reachable under the autouse hermetic patch below.
_REAL_STRICT = mode_mod._deploy_snapshot_strict


@pytest.fixture(autouse=True)
def _hermetic_strict_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every switch invocation now takes a strict snapshot first; a bare unit
    test must not shell out to kubectl nor sleep through the retry delays."""
    monkeypatch.setattr(mode_mod, "_deploy_snapshot_strict", lambda *a, **k: _fake_snap())


class TestMemAvailable:
    def test_parses_memavailable(self, tmp_path) -> None:
        f = tmp_path / "meminfo"
        f.write_text("MemTotal:       127535320 kB\nMemAvailable:   109666260 kB\n")
        with patch.object(mode_mod, "_MEMINFO", f):
            gb = mode_mod._mem_available_gb()
        assert gb is not None
        assert 104.0 < gb < 105.0  # 109666260 kB ~= 104.6 GiB

    def test_missing_file_returns_none(self, tmp_path) -> None:
        with patch.object(mode_mod, "_MEMINFO", tmp_path / "nope"):
            assert mode_mod._mem_available_gb() is None


class TestGpuComputePids:
    def test_empty_when_idle(self) -> None:
        with patch("subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="\n")
            assert mode_mod._gpu_compute_pids() == []

    def test_lists_pids(self) -> None:
        with patch("subprocess.run") as run:
            run.return_value = MagicMock(returncode=0, stdout="12345\n67890\n")
            assert mode_mod._gpu_compute_pids() == ["12345", "67890"]

    def test_handles_missing_nvidia_smi(self) -> None:
        with patch("subprocess.run", side_effect=FileNotFoundError()):
            assert mode_mod._gpu_compute_pids() == []


class TestModeNames:
    def test_mode_set(self) -> None:
        assert set(mode_mod._MODE_BY_NAME) == {"coder", "dedicated", "imagegen", "splat", "aidp"}

    def test_aliases_map_to_coder(self) -> None:
        assert mode_mod._ALIASES["coding"] == "coder"
        assert mode_mod._ALIASES["scribe"] == "coder"

    def test_choices_include_aliases(self) -> None:
        for c in ("coder", "dedicated", "imagegen", "splat", "aidp", "coding", "scribe"):
            assert c in mode_mod._CHOICES


def _snap(autosre=(1, 1, 1), scribe=(0, 0, 0), imagegen=(0, 0, 0), splat=(0, 0, 0), aidp=(0, 0, 0), util=None):
    """Build a deploy snapshot like mode_mod._deploy_snapshot(): tuples are (spec, ready, count)."""

    def mk(t):
        return {"spec": t[0], "ready": t[1], "count": t[2]}

    return {
        "autosre": mk(autosre),
        "meeting-scribe": mk(scribe),
        "imagegen": mk(imagegen),
        "splatfarm": mk(splat),
        "aidp": mk(aidp),
        "vllm_util": util,
    }


class TestActiveMode:
    """Detection reads CLUSTER reality (scribe running, live vLLM util), not the latch."""

    def test_scribe_running_means_coder_even_if_util_high(self) -> None:
        # The user's case: meeting-scribe is up, so it is coder, never dedicated.
        assert mode_mod._active_mode(_snap(scribe=(1, 1, 3), util=0.78)) == "coder"

    def test_dedicated_from_live_util_when_scribe_down(self) -> None:
        assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=0.78)) == "dedicated"

    def test_coder_from_live_util_when_scribe_down(self) -> None:
        # Sub-floor util consults the profile CM to break the aidp tie, so pin
        # it to shared here (a bare unit test must not shell out to kubectl).
        with patch.object(mode_mod, "_gpu_profile", return_value="shared"):
            assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=0.60)) == "coder"

    def test_configmap_fallback_when_util_unreadable(self) -> None:
        with patch.object(mode_mod, "_gpu_profile", return_value="dedicated"):
            assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=None)) == "dedicated"

    def test_coder_when_util_and_cm_unknown(self) -> None:
        with patch.object(mode_mod, "_gpu_profile", return_value=""):
            assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=None)) == "coder"

    def test_splat_detected_by_replicas(self) -> None:
        assert mode_mod._active_mode(_snap(splat=(1, 1, 1), util=0.78)) == "splat"

    def test_imagegen_detected_by_replicas(self) -> None:
        assert mode_mod._active_mode(_snap(imagegen=(1, 1, 1), util=0.78)) == "imagegen"

    def test_aidp_detected_by_replicas(self) -> None:
        assert mode_mod._active_mode(_snap(aidp=(1, 1, 12), util=0.40)) == "aidp"

    def test_aidp_cm_breaks_low_util_tie(self) -> None:
        # Mid-activation: aidp pods not ready yet, vLLM already at 0.40. The
        # ConfigMap says aidp, so detection must not misreport coder.
        with patch.object(mode_mod, "_gpu_profile", return_value="aidp"):
            assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=0.40)) == "aidp"

    def test_aidp_cm_fallback_when_util_unreadable(self) -> None:
        with patch.object(mode_mod, "_gpu_profile", return_value="aidp"):
            assert mode_mod._active_mode(_snap(scribe=(0, 0, 3), util=None)) == "aidp"

    def test_parse_vllm_util_from_args(self) -> None:
        deploy = {
            "spec": {
                "template": {"spec": {"containers": [{"args": ["serve", "--gpu-memory-utilization", "0.60", "--x"]}]}}
            }
        }
        assert mode_mod._parse_vllm_util(deploy) == 0.60


class TestModeModel:
    def test_json_shape(self) -> None:
        with (
            patch.object(mode_mod, "_active_mode", return_value="dedicated"),
            patch.object(mode_mod, "_is_switching", return_value=False),
            patch.object(mode_mod, "_deploy_snapshot", return_value=_fake_snap()),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["current"] == "dedicated"
        assert {m["name"] for m in data["modes"]} == {"coder", "dedicated", "imagegen", "splat", "aidp"}
        ded = next(m for m in data["modes"] if m["name"] == "dedicated")
        assert ded["active"] is True
        assert ded["deployed"] is True
        assert "label" in ded and "description" in ded


class TestModeShow:
    def test_no_arg_shows_status(self) -> None:
        with (
            patch.object(mode_mod, "_active_mode", return_value="coder"),
            patch.object(mode_mod, "_is_switching", return_value=False),
            patch.object(mode_mod, "_deploy_snapshot", return_value=_fake_snap()),
            patch.object(mode_mod, "_mem_available_gb", return_value=104.6),
            patch.object(mode_mod, "_gpu_compute_pids", return_value=[]),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode"])
        assert result.exit_code == 0
        assert "coder" in result.output
        assert "ACTIVE" in result.output


class TestSwitch:
    def test_coder_recovers_vllm_and_skips_scribe_restore_when_up(self) -> None:
        scale_calls: list[tuple[str, int]] = []
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_deployments_for", side_effect=lambda r, n: [f"dep-{r}"]),
            patch.object(
                mode_mod,
                "_scale",
                side_effect=lambda ns, dep, n: (scale_calls.append((dep, n)), (True, ""))[1],
            ),
            patch.object(mode_mod, "_spec_replicas", return_value=1),  # scribe already up
            patch.object(mode_mod, "_network_handoff"),
            patch.object(mode_mod, "_run") as run,
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "coder", "--yes"])
        assert result.exit_code == 0, result.output
        assert ("dep-autosre", 1) in scale_calls  # vLLM recovered to 1
        run.assert_not_called()  # scribe up -> no meeting-scribe re-deploy

    def test_coder_restores_scribe_when_fully_down(self) -> None:
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_deployments_for", side_effect=lambda r, n: [f"dep-{r}"]),
            patch.object(mode_mod, "_scale", return_value=(True, "")),
            patch.object(mode_mod, "_spec_replicas", return_value=0),  # scribe fully down
            patch.object(mode_mod, "_network_handoff"),
            patch.object(mode_mod, "_run", return_value=(0, "")) as run,
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "coder", "--yes"])
        assert result.exit_code == 0, result.output
        argvs = [call.args[0] for call in run.call_args_list]
        assert any(a[1:] == ["k3s", "deploy", "--stack", "meeting-scribe"] for a in argvs)

    def test_dedicated_delegates_to_autosre_up(self) -> None:
        calls: list[tuple[str, ...]] = []
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_network_handoff"),
            patch.object(
                mode_mod,
                "_autosre_dedicated",
                side_effect=lambda *a, **k: (calls.append(a), (0, ""))[1],
            ),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "dedicated", "--yes"])
        assert result.exit_code == 0, result.output
        assert ("up", "--yes") in calls

    def test_imagegen_delegates_to_sddc_imagegen_up(self) -> None:
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_network_handoff"),
            patch.object(mode_mod, "_run", return_value=(0, "")) as run,
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "imagegen", "--yes"])
        assert result.exit_code == 0, result.output
        argvs = [call.args[0] for call in run.call_args_list]
        assert any(a[1:] == ["imagegen", "up"] for a in argvs)

    def test_splat_scales_tenants_down_before_starting(self) -> None:
        scale_calls: list[tuple[str, int]] = []
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_deployments_for", side_effect=lambda r, n: [r]),
            patch.object(
                mode_mod,
                "_scale",
                side_effect=lambda ns, dep, n: (scale_calls.append((dep, n)), (True, ""))[1],
            ),
            patch.object(mode_mod, "_wait_for_drain"),
            patch.object(mode_mod, "_mem_available_gb", return_value=104.6),
            patch.object(mode_mod, "_network_handoff"),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "splat", "--yes"])
        assert result.exit_code == 0, result.output
        assert ("autosre", 0) in scale_calls
        assert ("splatfarm", 1) in scale_calls
        assert scale_calls.index(("autosre", 0)) < scale_calls.index(("splatfarm", 1))

    def test_splat_refuses_when_insufficient_memory(self) -> None:
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_deployments_for", side_effect=lambda r, n: [r]),
            patch.object(mode_mod, "_scale", return_value=(True, "")),
            patch.object(mode_mod, "_wait_for_drain"),
            patch.object(mode_mod, "_mem_available_gb", return_value=10.0),  # below default 40
            patch.object(mode_mod, "_network_handoff"),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "splat", "--yes"])
        assert result.exit_code != 0
        assert "available" in result.output.lower()

    def test_coding_alias_activates_coder(self) -> None:
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_activate") as act,
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "coding", "--yes"])
        assert result.exit_code == 0, result.output
        assert act.call_args.args[0] == "coder"

    def test_undeployed_target_errors(self) -> None:
        with patch.object(mode_mod, "_mode_deployed", return_value=False):
            result = CliRunner().invoke(cli, ["k3s", "mode", "dedicated", "--yes"])
        assert result.exit_code != 0
        assert "not deployed" in result.output.lower()

    def test_non_splat_activation_parks_splat(self) -> None:
        scale_calls: list[tuple[str, int]] = []
        with (
            patch.object(mode_mod, "_mode_deployed", return_value=True),
            patch.object(mode_mod, "_normalize_to_shared"),
            patch.object(mode_mod, "_deployments_for", side_effect=lambda r, n: [f"dep-{r}"]),
            patch.object(
                mode_mod,
                "_scale",
                side_effect=lambda ns, dep, n: (scale_calls.append((dep, n)), (True, ""))[1],
            ),
            patch.object(mode_mod, "_spec_replicas", return_value=1),
            patch.object(mode_mod, "_network_handoff"),
            patch.object(mode_mod, "_run"),
        ):
            result = CliRunner().invoke(cli, ["k3s", "mode", "coder", "--yes"])
        assert result.exit_code == 0, result.output
        # A leftover splatfarm (etcd-restored after a failed boot assert) must
        # be parked by ANY non-splat activation, or detection keeps saying splat.
        assert ("dep-splatfarm", 0) in scale_calls


class TestStrictSnapshot:
    def test_raises_when_kubectl_keeps_failing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            mode_mod,
            "_kubectl",
            lambda *a, **k: MagicMock(returncode=1, stdout="", stderr="apiserver storm"),
        )
        with pytest.raises(SddcError, match="cannot read cluster deployments"):
            _REAL_STRICT(retries=2, delay=0)

    def test_passes_through_on_readable_cluster(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            mode_mod,
            "_kubectl",
            lambda *a, **k: MagicMock(returncode=0, stdout='{"items": []}', stderr=""),
        )
        snap = _REAL_STRICT(retries=1, delay=0)
        assert snap["vllm_util"] is None
        assert snap[mode_mod._AIDP[0]]["count"] == 0

    def test_invalid_mode_rejected(self) -> None:
        result = CliRunner().invoke(cli, ["k3s", "mode", "bogus", "--yes"])
        assert result.exit_code != 0
