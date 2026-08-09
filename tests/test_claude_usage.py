"""Tests for `sddc claude usage` / `sddc claude sessions`.

ccusage is never invoked: the daily summarizers run against a captured-shape
fixture, and session scanning runs against synthetic JSONL written into a
tmp_path. Timing assertions use the module's own date helpers so they don't
depend on the test machine's timezone.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from click.testing import CliRunner

from sddc.cli import cli
from sddc.tools import claude_usage as cu

# ── ccusage daily fixture (real 20.0.5 shape: `period` + `modelBreakdowns`) ──

DAILY_FIXTURE: dict = {
    "daily": [
        {
            "period": "2026-05-27",
            "inputTokens": 100,
            "outputTokens": 50,
            "cacheCreationTokens": 10,
            "cacheReadTokens": 1000,
            "totalTokens": 1160,
            "totalCost": 1.50,
            "modelsUsed": ["claude-opus-4-7", "gpt-5.5"],
            "modelBreakdowns": [
                {
                    "modelName": "claude-opus-4-7",
                    "inputTokens": 80,
                    "outputTokens": 40,
                    "cacheCreationTokens": 10,
                    "cacheReadTokens": 900,
                    "cost": 1.20,
                },
                {
                    "modelName": "gpt-5.5",
                    "inputTokens": 20,
                    "outputTokens": 10,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 100,
                    "cost": 0.30,
                },
            ],
        },
        {
            "period": "2026-05-28",
            "inputTokens": 5,
            "outputTokens": 5,
            "cacheCreationTokens": 0,
            "cacheReadTokens": 50,
            "totalTokens": 60,
            "totalCost": 0.10,
            "modelsUsed": ["claude-opus-4-7"],
            "modelBreakdowns": [
                {
                    "modelName": "claude-opus-4-7",
                    "inputTokens": 5,
                    "outputTokens": 5,
                    "cacheCreationTokens": 0,
                    "cacheReadTokens": 50,
                    "cost": 0.10,
                },
            ],
        },
    ],
    "totals": {
        "inputTokens": 105,
        "outputTokens": 55,
        "cacheCreationTokens": 10,
        "cacheReadTokens": 1050,
        "totalTokens": 1220,
        "totalCost": 1.60,
    },
}


# ── agent classification + formatters ───────────────────────────────────────


@pytest.mark.parametrize(
    "model,expected",
    [
        ("claude-opus-4-7", "claude"),
        ("claude-sonnet-5", "claude"),
        ("claude-sonnet-4-6", "claude"),
        ("gpt-5.5", "codex"),
        ("o3-mini", "codex"),
        ("codex", "codex"),
        ("gemini-3-flash-preview", "gemini"),
        ("Qwen/Qwen3.6-35B-A3B-FP8", "qwen"),
        ("mystery-model", "other"),
        ("", "other"),
    ],
)
def test_agent_of(model, expected):
    assert cu.agent_of(model) == expected


def test_fmt_tokens():
    assert cu.fmt_tokens(500) == "500"
    assert cu.fmt_tokens(1_500) == "1.5k"
    assert cu.fmt_tokens(2_000_000) == "2.0M"
    assert cu.fmt_tokens(3_400_000_000) == "3.4B"


def test_fmt_duration():
    assert cu.fmt_duration(0) == "0m"
    assert cu.fmt_duration(45) == "45m"
    assert cu.fmt_duration(60) == "1h 0m"
    assert cu.fmt_duration(135) == "2h 15m"
    assert cu.fmt_duration(-5) == "0m"


# ── resolve_ccusage version-gating ──────────────────────────────────────────


def test_resolve_ccusage_env_override_verbatim(monkeypatch):
    monkeypatch.setenv("SDDC_CCUSAGE", "my ccusage --flag")
    assert cu.resolve_ccusage() == ["my", "ccusage", "--flag"]


def test_resolve_ccusage_path_match(monkeypatch):
    monkeypatch.delenv("SDDC_CCUSAGE", raising=False)
    monkeypatch.setattr(cu.shutil, "which", lambda n: "/usr/bin/ccusage" if n == "ccusage" else None)
    monkeypatch.setattr(cu, "_probe_version", lambda cmd: cu.CCUSAGE_PINNED)
    assert cu.resolve_ccusage() == ["/usr/bin/ccusage"]


def test_resolve_ccusage_path_mismatch_falls_back_to_npx(monkeypatch):
    monkeypatch.delenv("SDDC_CCUSAGE", raising=False)
    which = {"ccusage": "/usr/bin/ccusage", "npx": "/usr/bin/npx"}
    monkeypatch.setattr(cu.shutil, "which", lambda n: which.get(n))
    monkeypatch.setattr(cu, "_probe_version", lambda cmd: "19.0.0")
    assert cu.resolve_ccusage() == ["npx", "--yes", f"ccusage@{cu.CCUSAGE_PINNED}"]


def test_resolve_ccusage_no_runner_raises(monkeypatch):
    monkeypatch.delenv("SDDC_CCUSAGE", raising=False)
    monkeypatch.setattr(cu.shutil, "which", lambda n: None)
    with pytest.raises(RuntimeError):
        cu.resolve_ccusage()


# ── schema validation ───────────────────────────────────────────────────────


def test_validate_daily_schema_ok():
    cu.validate_daily_schema(DAILY_FIXTURE)  # no raise


def test_validate_daily_schema_missing_breakdowns():
    bad = json.loads(json.dumps(DAILY_FIXTURE))
    del bad["daily"][0]["modelBreakdowns"]
    with pytest.raises(RuntimeError, match="modelBreakdowns"):
        cu.validate_daily_schema(bad)


def test_validate_daily_schema_missing_totals():
    bad = {"daily": []}
    with pytest.raises(RuntimeError, match="totals"):
        cu.validate_daily_schema(bad)


# ── daily summarizers ───────────────────────────────────────────────────────


def test_summarize_daily_all():
    rows, totals = cu.summarize_daily(DAILY_FIXTURE, "all")
    assert [r["date"] for r in rows] == ["2026-05-27", "2026-05-28"]
    assert rows[0]["cost"] == 1.50
    assert totals["totalTokens"] == 1220
    assert totals["cost"] == 1.60


def test_summarize_daily_claude_only():
    rows, totals = cu.summarize_daily(DAILY_FIXTURE, "claude")
    assert len(rows) == 2
    # day0 claude: 80+40+10+900 = 1030 tokens, $1.20
    assert rows[0]["totalTokens"] == 1030
    assert rows[0]["cost"] == 1.20
    assert rows[0]["models"] == ["claude-opus-4-7"]
    assert totals["totalTokens"] == 1090
    assert totals["cost"] == pytest.approx(1.30)


def test_summarize_daily_agent_with_no_data_drops_days():
    rows, totals = cu.summarize_daily(DAILY_FIXTURE, "gemini")
    assert rows == []
    assert totals["totalTokens"] == 0


def test_summarize_by_model():
    rows, totals = cu.summarize_by_model(DAILY_FIXTURE, "all")
    # cost-desc: claude ($1.30) before gpt ($0.30)
    assert [r["model"] for r in rows] == ["claude-opus-4-7", "gpt-5.5"]
    assert rows[0]["agent"] == "claude"
    assert rows[0]["totalTokens"] == 1090
    assert rows[0]["cost"] == pytest.approx(1.30)
    assert totals["totalTokens"] == 1220
    assert totals["cost"] == pytest.approx(1.60)


def test_summarize_by_model_agent_filter():
    rows, _ = cu.summarize_by_model(DAILY_FIXTURE, "codex")
    assert [r["model"] for r in rows] == ["gpt-5.5"]


# ── session scanning ────────────────────────────────────────────────────────

BASE = datetime(2026, 5, 27, 3, 0, 0)


def _ts(mins: int) -> str:
    return (BASE + timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _assistant(mins: int, *, model="claude-opus-4-7", usage=None, tool=False) -> dict:
    content = [{"type": "text", "text": "ok"}]
    if tool:
        content.append({"type": "tool_use", "name": "Bash", "input": {}})
    msg: dict = {"model": model, "content": content}
    if usage is not None:
        msg["usage"] = usage
    return {"type": "assistant", "timestamp": _ts(mins), "message": msg}


def _user(mins: int) -> dict:
    return {"type": "user", "timestamp": _ts(mins), "message": {"content": "hi"}}


def _write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def _projects(tmp_path):
    d = tmp_path / "projects"
    d.mkdir(exist_ok=True)
    return d


def test_scan_normal_session(tmp_path):
    proj = _projects(tmp_path) / "-home-delladmin-sddcinfo"
    _write(
        proj / "s1.jsonl",
        [
            _user(0),
            _assistant(
                1,
                usage={
                    "input_tokens": 10,
                    "output_tokens": 20,
                    "cache_creation_input_tokens": 5,
                    "cache_read_input_tokens": 100,
                },
                tool=True,
            ),
            _user(2),
            _assistant(3, usage={"input_tokens": 1, "output_tokens": 2}),  # missing cache keys
        ],
    )
    out = cu.scan_sessions(_projects(tmp_path), "2000-01-01", "2100-01-01")
    assert len(out) == 1
    s = out[0]
    assert s.project == "sddcinfo"
    assert s.messages == 4
    assert s.tool_calls == 1
    assert s.tokens == 138  # 135 + 3 (cache keys absent → 0)
    assert s.top_model == "claude-opus-4-7"
    assert s.duration_mins == 3
    assert s.active_mins == 3  # three 1-min gaps, all ≤ idle


def test_scan_ignores_non_conversation_records_for_timing(tmp_path):
    proj = _projects(tmp_path) / "-x-proj"
    _write(
        proj / "s.jsonl",
        [
            {"type": "attachment", "timestamp": _ts(-60)},
            {"type": "system", "timestamp": _ts(-30)},
            _user(0),
            _assistant(5, usage={"input_tokens": 1, "output_tokens": 1}),
            {"type": "system", "timestamp": _ts(139)},  # trailing, past last turn
            {"type": "attachment", "timestamp": _ts(200)},
        ],
    )
    out = cu.scan_sessions(_projects(tmp_path), "2000-01-01", "2100-01-01")
    assert len(out) == 1
    s = out[0]
    assert s.messages == 2  # only the user + assistant turns
    assert s.duration_mins == 5  # NOT 200+, non-turn records ignored
    assert s.active_mins == 5


def test_scan_idle_gap_excluded_from_active(tmp_path):
    proj = _projects(tmp_path) / "-x-proj"
    _write(proj / "s.jsonl", [_user(0), _assistant(2), _user(20), _assistant(22)])
    out = cu.scan_sessions(_projects(tmp_path), "2000-01-01", "2100-01-01", idle_minutes=5)
    s = out[0]
    assert s.duration_mins == 22
    assert s.active_mins == 4  # 2 + (18 idle, excluded) + 2


def test_scan_summary_only_file_skipped(tmp_path):
    proj = _projects(tmp_path) / "-repos-meeting-scribe"
    _write(proj / "autosre-trust.jsonl", [{"type": "summary", "summary": "x", "leafUuid": "abc"}])
    assert cu.scan_sessions(_projects(tmp_path), "2000-01-01", "2100-01-01") == []


def test_scan_project_filter(tmp_path):
    root = _projects(tmp_path)
    _write(root / "-home-a-alpha" / "s.jsonl", [_user(0), _assistant(1)])
    _write(root / "-home-b-beta" / "s.jsonl", [_user(0), _assistant(1)])
    out = cu.scan_sessions(root, "2000-01-01", "2100-01-01", project_filter="alpha")
    assert [s.project for s in out] == ["alpha"]


def test_scan_date_range_overlap(tmp_path):
    proj = _projects(tmp_path) / "-x-proj"
    _write(proj / "s.jsonl", [_user(0), _assistant(1)])
    session_date = cu._local_date(cu._parse_ts(_ts(0)))
    day_before = (datetime.fromisoformat(session_date).date() - timedelta(days=1)).isoformat()
    # In-range when window covers the session date.
    assert len(cu.scan_sessions(_projects(tmp_path), session_date, session_date)) == 1
    # Excluded when window ends before the session started.
    assert cu.scan_sessions(_projects(tmp_path), day_before, day_before) == []


# ── CLI smoke ────────────────────────────────────────────────────────────────


def test_cli_usage_json(monkeypatch):
    monkeypatch.setattr(cu, "resolve_ccusage", lambda: ["fake"])
    monkeypatch.setattr(cu, "run_ccusage_daily", lambda prefix, since, until: DAILY_FIXTURE)
    result = CliRunner().invoke(cli, ["--json", "claude", "usage", "--days", "7"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["by"] == "day"
    assert len(payload["days"]) == 2
    assert payload["totals"]["totalTokens"] == 1220


def test_cli_usage_by_model_json(monkeypatch):
    monkeypatch.setattr(cu, "resolve_ccusage", lambda: ["fake"])
    monkeypatch.setattr(cu, "run_ccusage_daily", lambda prefix, since, until: DAILY_FIXTURE)
    result = CliRunner().invoke(cli, ["--json", "claude", "usage", "--by-model"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["by"] == "model"
    assert payload["models"][0]["model"] == "claude-opus-4-7"


def test_cli_usage_human_renders(monkeypatch):
    monkeypatch.setattr(cu, "resolve_ccusage", lambda: ["fake"])
    monkeypatch.setattr(cu, "run_ccusage_daily", lambda prefix, since, until: DAILY_FIXTURE)
    result = CliRunner().invoke(cli, ["claude", "usage", "--days", "7"])
    assert result.exit_code == 0, result.output
    assert "Total" in result.output
    assert "2026-05-27" in result.output


def test_cli_usage_ccusage_missing(monkeypatch):
    def boom():
        raise RuntimeError("ccusage is not available")

    monkeypatch.setattr(cu, "resolve_ccusage", boom)
    result = CliRunner().invoke(cli, ["claude", "usage"])
    assert result.exit_code != 0
    assert "ccusage is not available" in result.output


def test_cli_sessions_json(monkeypatch, tmp_path):
    proj = _projects(tmp_path) / "-home-delladmin-sddcinfo"
    _write(proj / "s1.jsonl", [_user(0), _assistant(1, usage={"input_tokens": 3, "output_tokens": 4})])
    monkeypatch.setattr(cu, "CLAUDE_PROJECTS_DIR", _projects(tmp_path))
    result = CliRunner().invoke(cli, ["--json", "claude", "sessions", "--days", "36500"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["totals"]["sessions"] == 1
    assert payload["sessions"][0]["project"] == "sddcinfo"
    assert payload["sessions"][0]["tokens"] == 7
