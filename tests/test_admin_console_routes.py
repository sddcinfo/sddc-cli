"""Tests for the control-card routes (jobs + gpu) and static shell serving."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from sddc.admin_console import jobs
from sddc.admin_console.app import build_app


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, gb10_host):
    # gb10_host pins the appliance profile: /api/admin/gpu/* is gb10-only, so the
    # host gate 403s it before auth on any other host.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    # Never spawn a real transient unit; pretend the launch succeeds + stays active.
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (0, "", ""))
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: {"ActiveState": "active"})


@pytest.fixture
def client(admin_realm):
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


def test_shell_served_after_signin(client):
    r = client.get("/")
    assert r.status_code == 200 and "GB10 Admin" in r.text and "app.js" in r.text


def test_static_assets_served(client):
    assert client.get("/static/js/app.js").status_code == 200
    assert client.get("/static/css/admin.css").status_code == 200


def test_gpu_status_returns_mode_model(client, monkeypatch):
    from sddc.admin_console import cli_exec

    model = {"current": "coder", "switching": False, "modes": [{"name": "coder", "active": True}]}
    # The handler offloads the read to a worker thread via probe_async.run_json,
    # which resolves cli_exec.run_json at call time; patch it at that seam.
    monkeypatch.setattr(cli_exec, "run_json", lambda argv, **k: model)
    r = client.get("/api/admin/gpu/status")
    assert r.status_code == 200
    assert r.json()["current"] == "coder"
    assert r.json()["modes"][0]["name"] == "coder"


def test_gpu_mode_requires_confirm(client):
    r = client.post("/api/admin/gpu/mode", json={"name": "dedicated"})
    assert r.status_code == 400 and r.json()["error"] == "confirm_required"


def test_gpu_mode_rejects_invalid_name(client):
    r = client.post("/api/admin/gpu/mode", json={"name": "Bad Name!", "confirm": True})
    assert r.status_code == 400 and r.json()["error"] == "invalid_mode"


def test_gpu_mode_starts_job_with_confirm(client):
    r = client.post("/api/admin/gpu/mode", json={"name": "dedicated", "confirm": True})
    assert r.status_code == 200
    assert r.json()["job_id"]


def test_gpu_repair_needs_no_confirm(client):
    r = client.post("/api/admin/gpu/repair", json={})
    assert r.status_code == 200 and r.json()["job_id"]


def test_gpu_second_mutation_is_busy(client):
    a = client.post("/api/admin/gpu/mode", json={"name": "dedicated", "confirm": True})
    assert a.status_code == 200
    b = client.post("/api/admin/gpu/mode", json={"name": "coder", "confirm": True})
    assert b.status_code == 409 and b.json()["error"] == "busy"


def test_jobs_list_requires_auth():
    # A fresh (unauthenticated) client is rejected.
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.get("/api/admin/jobs").status_code == 401


def test_jobs_list_after_action(client):
    client.post("/api/admin/gpu/repair", json={})
    r = client.get("/api/admin/jobs")
    assert r.status_code == 200
    assert any(j["label"] == "gpu:repair" for j in r.json()["jobs"])
