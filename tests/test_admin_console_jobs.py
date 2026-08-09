"""Tests for the durable job runner + streaming (transient-unit semantics)."""

from __future__ import annotations

import asyncio

import pytest

from sddc.admin_console import jobs, stream


@pytest.fixture(autouse=True)
def _console_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))


def _fake_systemd_run_ok(monkeypatch):
    launched = []

    def fake(unit, argv):
        launched.append((unit, argv))
        return 0, "", ""

    monkeypatch.setattr(jobs, "_systemd_run", fake)
    return launched


def _fake_show(monkeypatch, props):
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: dict(props))


def test_start_launches_transient_unit(monkeypatch):
    launched = _fake_systemd_run_ok(monkeypatch)
    _fake_show(monkeypatch, {"ActiveState": "active"})
    runner = jobs.JobRunner()
    rec = asyncio.run(runner.start(["sddc", "k3s", "status"], label="k3s", mutating=False))
    assert rec.unit == jobs.unit_name(rec.id)
    assert rec.unit.startswith("sddc-admin-job-")
    assert launched and launched[0][0] == rec.unit
    assert jobs._meta_path(rec.id).exists()


def test_launch_failure_raises_and_marks_failed(monkeypatch):
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (1, "", "boom"))
    runner = jobs.JobRunner()
    with pytest.raises(jobs.JobLaunchError):
        asyncio.run(runner.start(["x"], label="x", mutating=False))


def test_mutating_single_flight_returns_busy(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(monkeypatch, {"ActiveState": "active"})  # first job stays running
    runner = jobs.JobRunner()
    first = asyncio.run(runner.start(["a"], label="dedicated", mutating=True))
    with pytest.raises(jobs.JobBusy) as exc:
        asyncio.run(runner.start(["b"], label="k3s", mutating=True))
    assert exc.value.job_id == first.id


def test_non_mutating_not_serialized(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(monkeypatch, {"ActiveState": "active"})
    runner = jobs.JobRunner()
    a = asyncio.run(runner.start(["a"], label="r", mutating=False))
    b = asyncio.run(runner.start(["b"], label="r", mutating=False))
    assert a.id != b.id  # both allowed


def test_status_succeeded(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(
        monkeypatch, {"ActiveState": "inactive", "Result": "success", "ExecMainStatus": "0", "LoadState": "loaded"}
    )
    runner = jobs.JobRunner()
    rec = asyncio.run(runner.start(["a"], label="r", mutating=False))
    assert runner.status(rec.id).status == "succeeded"


def test_status_failed(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(
        monkeypatch, {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "1", "LoadState": "loaded"}
    )
    runner = jobs.JobRunner()
    rec = asyncio.run(runner.start(["a"], label="r", mutating=False))
    assert runner.status(rec.id).status == "failed"


def test_status_interrupted_when_unit_gone(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(monkeypatch, {})  # unit reaped/gone, no terminal recorded
    runner = jobs.JobRunner()
    rec = asyncio.run(runner.start(["a"], label="r", mutating=False))
    assert runner.status(rec.id).status == "interrupted"


def test_terminal_status_persists_after_unit_gone(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    # First observe success...
    _fake_show(
        monkeypatch, {"ActiveState": "inactive", "Result": "success", "ExecMainStatus": "0", "LoadState": "loaded"}
    )
    runner = jobs.JobRunner()
    rec = asyncio.run(runner.start(["a"], label="r", mutating=False))
    assert runner.status(rec.id).status == "succeeded"
    # ...now the unit is gone (--collect reaped it); verdict must stick.
    _fake_show(monkeypatch, {})
    assert runner.status(rec.id).status == "succeeded"


def test_mutating_pointer_clears_when_job_terminal(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    # First job finishes successfully.
    _fake_show(
        monkeypatch, {"ActiveState": "inactive", "Result": "success", "ExecMainStatus": "0", "LoadState": "loaded"}
    )
    runner = jobs.JobRunner()
    asyncio.run(runner.start(["a"], label="dedicated", mutating=True))
    # A new mutating job is now allowed (stale pointer cleared).
    second = asyncio.run(runner.start(["b"], label="k3s", mutating=True))
    assert second.status == "running" or second.id


def test_list_enumerates(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    _fake_show(monkeypatch, {"ActiveState": "active"})
    runner = jobs.JobRunner()
    asyncio.run(runner.start(["a"], label="r", mutating=False))
    asyncio.run(runner.start(["b"], label="r", mutating=False))
    assert len(runner.list()) == 2


# ─── stream ──────────────────────────────────────────────────────


def test_stream_readonly_yields_output_and_sentinel():
    async def collect():
        out = []
        async for chunk in stream.stream_readonly(["printf", "hello\\nworld\\n"]):
            out.append(chunk)
        return "".join(out)

    text = asyncio.run(collect())
    assert "hello" in text and "world" in text
    assert f"{stream.EXIT_SENTINEL} 0" in text


def test_tail_job_unknown_job_emits_sentinel(monkeypatch):
    _fake_systemd_run_ok(monkeypatch)
    runner = jobs.JobRunner()

    async def collect():
        out = []
        async for chunk in stream.tail_job(runner, "doesnotexist"):
            out.append(chunk)
        return "".join(out)

    assert "unknown-job" in asyncio.run(collect())
