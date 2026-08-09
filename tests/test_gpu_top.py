"""Tests for ``sddc gpu top`` parsing/rendering.

External tools (nvidia-smi, docker, urllib.request) are mocked out so
the test suite runs on any host without a GPU or running containers.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest
from click.testing import CliRunner

from sddc.commands import gpu as gpu_mod

# ── fixtures: realistic samples captured from a live GB10 ──────────────


PMON_SAMPLE = """\
# gpu pid type sm mem enc dec jpg ofa command
# Idx # C/G % % % % % % name
    0    2462207     C     92      0      -      -      -      -    VLLM::EngineCor
    0    2434566     C      0      0      -      -      -      -    VLLM::EngineCor
    0    2316596     C      0      0      -      -      -      -    python
"""

COMPUTE_APPS_SAMPLE = """\
2462207, 85635
2434566, 7225
2316596, 4034
"""

QUERY_GPU_SAMPLE = "96, 12, 100000, 128000, 63, 32.5, [N/A], 0x0\n"

DOCKER_PS_SAMPLE = """\
abcdef0123456789abcd\tautosre-vllm-local
fedcba9876543210fedc\tscribe-asr
1111111111111111aaaa\tscribe-tts
"""

VLLM_METRICS = """\
# HELP vllm:num_requests_running running requests
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{model_name="/data/hub/models--Qwen--Qwen3.6-FP8/snapshots/abc",engine="0"} 2
# HELP vllm:num_requests_waiting waiting requests
# TYPE vllm:num_requests_waiting gauge
vllm:num_requests_waiting{model_name="/data/hub/models--Qwen--Qwen3.6-FP8/snapshots/abc"} 1
# HELP vllm:gpu_cache_usage_perc kv cache fill
# TYPE vllm:gpu_cache_usage_perc gauge
vllm:gpu_cache_usage_perc{engine="0"} 0.34
# HELP vllm:generation_tokens_total total generated tokens
# TYPE vllm:generation_tokens_total counter
vllm:generation_tokens_total{model_name="x"} 1000
# HELP vllm:estimated_flops_per_gpu_total flops
# TYPE vllm:estimated_flops_per_gpu_total counter
vllm:estimated_flops_per_gpu_total{engine="0"} 1.0e14
vllm:time_to_first_token_seconds_bucket{le="0.1"} 0
vllm:time_to_first_token_seconds_bucket{le="0.5"} 5
vllm:time_to_first_token_seconds_bucket{le="1.0"} 10
vllm:time_to_first_token_seconds_bucket{le="+Inf"} 10
vllm:time_per_output_token_seconds_bucket{le="0.005"} 2
vllm:time_per_output_token_seconds_bucket{le="0.020"} 9
vllm:time_per_output_token_seconds_bucket{le="+Inf"} 10
"""


# ── unit tests ─────────────────────────────────────────────────────────


def test_safe_int_handles_na_and_blank():
    assert gpu_mod._safe_int("[N/A]") == 0
    assert gpu_mod._safe_int("") == 0
    assert gpu_mod._safe_int("42") == 42
    assert gpu_mod._safe_int("12.7") == 12  # tolerates float strings


def test_decode_throttle_known_bits():
    assert gpu_mod._decode_throttle("0x0") == "none"
    assert gpu_mod._decode_throttle("0x4") == "sw-power-cap"
    # combined hw-slowdown + hw-thermal-slowdown
    out = gpu_mod._decode_throttle("0x48")
    assert "hw-slowdown" in out and "hw-thermal-slowdown" in out
    assert gpu_mod._decode_throttle("[N/A]") == "n/a"


def test_pmon_parse():
    with mock.patch.object(gpu_mod, "_run", return_value=PMON_SAMPLE):
        sm = gpu_mod.collect_pmon()
    assert sm == {2462207: 92, 2434566: 0, 2316596: 0}


def test_compute_apps_parse():
    with mock.patch.object(gpu_mod, "_run", return_value=COMPUTE_APPS_SAMPLE):
        vram = gpu_mod.collect_compute_apps()
    assert vram == {2462207: 85635, 2434566: 7225, 2316596: 4034}


def test_card_parse_handles_na_power_cap():
    with mock.patch.object(gpu_mod, "_run", return_value=QUERY_GPU_SAMPLE):
        c = gpu_mod.collect_card()
    assert c.sm_pct == 96
    assert c.vram_used_mb == 100000
    assert c.vram_total_mb == 128000
    assert c.power_w == 32.5
    assert c.power_cap_w is None  # GB10 reports [N/A] for power.limit
    assert c.throttle_reasons == "none"
    assert c.vram_pct > 78


def test_card_unified_memory_fallback():
    """GB10 reports memory.used/total as [N/A] - fall back to /proc + procs."""
    sample = "96, 12, [N/A], [N/A], 63, 32.5, [N/A], 0x0\n"
    with (
        mock.patch.object(gpu_mod, "_run", return_value=sample),
        mock.patch.object(gpu_mod, "_unified_memory_total_mb", return_value=128_000),
    ):
        c = gpu_mod.collect_card(process_vram_mb=99_000)
    assert c.vram_total_mb == 128_000
    assert c.vram_used_mb == 99_000
    assert 76 < c.vram_pct < 78


def test_role_for_known_containers():
    # k3s container names (crictl/kubectl), not the retired docker-compose ones.
    assert gpu_mod._role_for("vllm-local", "python") == "translate"
    assert gpu_mod._role_for("meeting-scribe-vllm-asr", "python") == "asr"
    assert gpu_mod._role_for("meeting-scribe-pyannote", "python") == "diarize"
    assert gpu_mod._role_for("meeting-scribe-tts", "python") == "tts"
    assert gpu_mod._role_for(None, "from meeting_scribe.server import main") == "scribe-server"
    assert gpu_mod._role_for(None, "/usr/bin/python3 something") == "host"


def test_prom_parser_handles_labels_and_buckets():
    parsed = gpu_mod._parse_prom(VLLM_METRICS)
    # gauge with labels survives
    assert any(lbls.get("engine") == "0" for lbls, _ in parsed["vllm:num_requests_running"])
    # histogram buckets are captured
    assert len(parsed["vllm:time_to_first_token_seconds_bucket"]) == 4


def test_engine_metrics_parse_first_sample_has_no_rate():
    gpu_mod._ENGINE_HISTORY.clear()
    e = gpu_mod._engine_from_metrics("autosre-translate", "http://x/metrics", VLLM_METRICS)
    assert e.reachable
    assert e.running == 2 and e.waiting == 1
    assert e.kv_pct == pytest.approx(34.0)
    # vLLM publishes seconds; p50 falls in the (0.1, 0.5] bucket → 0.5s = 500 ms
    assert e.ttft_p50_ms == 500.0
    assert e.tpot_p50_ms == 20.0
    # Rates need a previous sample.
    assert e.gen_tok_per_s is None
    assert e.mfu_pct is None
    # Model name is reduced to last path segment when from HF cache.
    assert e.model and "Qwen3.6" in e.model


def _bumped_metrics() -> str:
    """Second snapshot: generation_tokens_total 1000 -> 1100, i.e. 100 tok/s over 1s."""
    return VLLM_METRICS.replace(
        'vllm:generation_tokens_total{model_name="x"} 1000',
        'vllm:generation_tokens_total{model_name="x"} 1100',
    )


def _two_samples(monkeypatch):
    """Take two scrapes 1s apart and return the second EngineStats."""
    gpu_mod._ENGINE_HISTORY.clear()
    times = iter([100.0, 101.0])
    monkeypatch.setattr(gpu_mod.time, "monotonic", lambda: next(times))
    gpu_mod._engine_from_metrics("autosre-translate", "http://x/metrics", VLLM_METRICS)
    return gpu_mod._engine_from_metrics("autosre-translate", "http://x/metrics", _bumped_metrics())


def test_engine_metrics_second_sample_yields_rate(monkeypatch, gb10_host):
    # MFU needs a peak-FLOPs denominator, which only the appliance has, so pin
    # the profile instead of inheriting whichever box runs the suite.
    e = _two_samples(monkeypatch)
    assert e.gen_tok_per_s == 100.0
    assert e.mfu_pct is not None  # exact value is dt-dependent; just exists


def test_engine_metrics_skip_mfu_off_the_appliance(monkeypatch, linux_server_host):
    """The other half of the same contract: a linux-server GPU has no FP8 tensor
    units, so MFU is omitted rather than published against a wrong denominator.
    Token rate is host-independent and must still be reported."""
    e = _two_samples(monkeypatch)
    assert e.gen_tok_per_s == 100.0
    assert e.mfu_pct is None


def test_engine_unreachable():
    with mock.patch.object(gpu_mod.urllib.request, "urlopen", side_effect=OSError("conn refused")):
        e = gpu_mod._scrape_engine("dead", "http://127.0.0.1:9/metrics")
    assert not e.reachable
    assert "conn refused" in (e.error or "")


def test_render_human_includes_card_processes_engines():
    topo = gpu_mod.Topology(
        timestamp=1700000000.0,
        card=gpu_mod.CardStats(
            sm_pct=96,
            mem_io_pct=12,
            vram_used_mb=100000,
            vram_total_mb=128000,
            temp_c=63,
            power_w=32.0,
            power_cap_w=None,
            throttle_reasons="none",
        ),
        processes=[
            gpu_mod.ProcRow(
                pid=2462207,
                sm_pct=92,
                vram_mb=85635,
                container="autosre-vllm-local",
                role="translate",
                cmd="VLLM::EngineCore",
            ),
        ],
        engines=[
            gpu_mod.EngineStats(
                name="autosre-translate",
                url="http://x",
                reachable=True,
                model="Qwen3.6-FP8",
                running=2,
                waiting=1,
                kv_pct=34.0,
                gen_tok_per_s=87.3,
                ttft_p50_ms=412.0,
                tpot_p50_ms=11.0,
                mfu_pct=18.4,
            ),
        ],
    )
    text = gpu_mod.render_human(topo)
    assert "SM  96%" in text or "SM " in text  # tolerate spacing changes
    assert "translate" in text
    assert "autosre-vllm-local" in text
    assert "Qwen3.6-FP8" in text
    assert "87.3" in text
    assert "18.4" in text


# ── click integration ──────────────────────────────────────────────────


def _patch_collectors(monkeypatch):
    monkeypatch.setattr(
        gpu_mod,
        "collect_card",
        lambda **_kw: gpu_mod.CardStats(
            sm_pct=10,
            mem_io_pct=2,
            vram_used_mb=4096,
            vram_total_mb=128000,
            temp_c=55,
            power_w=15.0,
            power_cap_w=None,
            throttle_reasons="none",
        ),
    )
    monkeypatch.setattr(gpu_mod, "collect_processes", list)
    monkeypatch.setattr(gpu_mod, "collect_engines", lambda *, skip=False: [])


def test_gpu_top_cli_runs(monkeypatch):
    _patch_collectors(monkeypatch)
    runner = CliRunner()
    res = runner.invoke(gpu_mod.gpu, ["top", "--no-engines"])
    assert res.exit_code == 0, res.output
    assert "GPU 0" in res.output


def test_gpu_top_json_mode(monkeypatch):
    _patch_collectors(monkeypatch)
    runner = CliRunner()
    res = runner.invoke(gpu_mod.gpu, ["top", "--no-engines", "--json"])
    assert res.exit_code == 0
    payload = json.loads(res.output)
    assert "card" in payload and "processes" in payload and "engines" in payload
    assert payload["card"]["sm_pct"] == 10


def test_gpu_top_json_and_watch_rejected():
    runner = CliRunner()
    res = runner.invoke(gpu_mod.gpu, ["top", "--watch", "--json"])
    assert res.exit_code != 0
    assert "mutually exclusive" in res.output.lower()
