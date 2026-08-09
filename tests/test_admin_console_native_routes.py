"""Tests for the native Phase-B status routes: ppt, system, observability.

Status reads mock the probe seams (``probes.run_text`` / ``probes.http_probe``)
so a flaky uplink or a down backend resolves to a deterministic ``state`` token
rather than reaching the network. Pins: system probe failure -> ``down`` with
detail (never a silent warm-up mask), warming only on a real 503; observability
severity tally. (WARP egress is no longer a native route: it is the wgcf path
reverse-proxied by ``warp_proxy``, covered by test_admin_console_warp_proxy.)
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from sddc.admin_console import jobs, probes
from sddc.admin_console.app import build_app


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path, gb10_host):
    # gb10_host pins the appliance profile: update/radio/splat sit behind the
    # console's gb10-only host gate, which 403s before auth on any other host.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(jobs, "_systemd_run", lambda unit, argv: (0, "", ""))
    monkeypatch.setattr(jobs.systemd_user, "show", lambda unit, *p: {"ActiveState": "active"})


@pytest.fixture
def client(admin_realm):
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.post("/api/admin/authorize", json={"password": admin_realm}).status_code == 200
    return c


class _Resp:
    def __init__(self, status, payload=None, no_json=False):
        self.status_code = status
        self._payload = payload
        self._no_json = no_json

    def json(self):
        if self._no_json:
            raise ValueError("not json")
        return self._payload


def _probe_returning(resp):
    async def _fake(url, *, verify=True):
        return resp

    return _fake


def _probe_raising(exc):
    async def _fake(url, *, verify=True):
        raise exc

    return _fake


# --- system ----------------------------------------------------------------


def test_system_down_on_connect_failure(client, monkeypatch):
    monkeypatch.setattr(probes, "http_probe", _probe_raising(httpx.ConnectError("refused")))
    d = client.get("/api/admin/system/status").json()
    assert d["main"] == "down" and d["state"] == "down"
    assert d["detail"] and d["backends"] == {}


def test_system_warming_only_on_503(client, monkeypatch):
    monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(503, no_json=True)))
    d = client.get("/api/admin/system/status").json()
    assert d["main"] == "warming" and d["state"] == "warn"


def test_system_reachable_when_auth_gated(client, monkeypatch):
    monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(200, {"error": "auth_required"})))
    d = client.get("/api/admin/system/status").json()
    assert d["main"] == "reachable" and d["state"] == "ok"


def test_system_passes_through_rich_backends(client, monkeypatch):
    payload = {"main": "reachable", "backends": {"asr": {"ready": True}}, "warp_degraded": True}
    monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(200, payload)))
    d = client.get("/api/admin/system/status").json()
    assert d["backends"]["asr"]["ready"] is True and d["warp_degraded"] is True


def test_system_aidp_auth_gate_is_reachable(client, monkeypatch):
    """The aidp console answers the unauthenticated probe with exactly
    401 {"detail": "unauthorized"}: a healthy console, not an outage."""
    monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(401, {"detail": "unauthorized"})))
    d = client.get("/api/admin/system/status").json()
    assert d["main"] == "reachable" and d["state"] == "ok"
    assert "auth-gated" in d["detail"]


def test_system_404_and_500_are_down(client, monkeypatch):
    """A non-success answer proves only that SOMETHING holds :443 (a Go 404
    page, a broken app); it must never read as reachable."""
    for status in (404, 500):
        monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(status, no_json=True)))
        d = client.get("/api/admin/system/status").json()
        assert d["main"] == "down" and d["state"] == "down"
        assert str(status) in d["detail"]


# --- ppt -------------------------------------------------------------------


def test_ppt_up(client, monkeypatch):
    monkeypatch.setattr(probes, "http_probe", _probe_returning(_Resp(200)))
    d = client.get("/api/admin/ppt/status").json()
    assert d["state"] == "up" and d["http"] == 200


def test_ppt_down(client, monkeypatch):
    monkeypatch.setattr(probes, "http_probe", _probe_raising(httpx.ConnectError("nope")))
    d = client.get("/api/admin/ppt/status").json()
    assert d["state"] == "down" and d["detail"]


# --- observability ---------------------------------------------------------


def test_security_tally_high_is_error(client, monkeypatch):
    findings = (
        '[{"severity":"high","type":"dependabot","repo":"a"},{"severity":"medium","type":"code-scanning","repo":"a"}]'
    )
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (0, findings, ""))
    d = client.get("/api/admin/security/status").json()
    assert d["state"] == "error" and d["total"] == 2
    assert d["by_severity"] == {"high": 1, "medium": 1}


def test_security_clean_is_ok(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (0, "[]", ""))
    d = client.get("/api/admin/security/status").json()
    assert d["state"] == "ok" and d["total"] == 0 and "no open" in d["text"]


def test_security_cli_failure_is_error(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (1, "", "boom"))
    d = client.get("/api/admin/security/status").json()
    assert d["state"] == "error" and "boom" in d["detail"]


def test_security_missing_command_is_unavailable(client, monkeypatch):
    # The appliance sddc-cli (public main) has no `security` command.
    usage = "Usage: sddc [OPTIONS] COMMAND [ARGS]...\nError: No such command 'security'."
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (2, "", usage))
    d = client.get("/api/admin/security/status").json()
    assert d["state"] == "none" and "unavailable" in d["text"]


# --- control (k3s/imagegen) JSON status fallback ---------------------------


class _Proc:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


def test_control_json_status_parsed(client, monkeypatch):
    from sddc.admin_console.routes import control

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: _Proc(0, '{"state":"ok","text":"all good"}'))
    d = client.get("/api/admin/k3s/status").json()
    assert d["state"] == "ok" and d["text"] == "all good"


def test_control_json_status_bad_json_is_error(client, monkeypatch):
    from sddc.admin_console.routes import control

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: _Proc(0, "not json"))
    d = client.get("/api/admin/k3s/status").json()
    assert d["state"] == "error"


def test_control_json_status_nonzero_is_error(client, monkeypatch):
    from sddc.admin_console.routes import control

    monkeypatch.setattr(control.subprocess, "run", lambda *a, **k: _Proc(1, "", "kubectl exploded"))
    d = client.get("/api/admin/k3s/status").json()
    assert d["state"] == "error" and "kubectl exploded" in d["text"]


# --- k3s topology (rich cluster view) --------------------------------------


def test_k3s_topology_parsed(client, monkeypatch):
    from sddc.admin_console.routes import k3s_view

    payload = (
        '{"state":"ok","summary":"1/1 nodes Ready","nodes":[{"name":"n1"}],"namespaces":{},"services":[],"helm":[]}'
    )
    monkeypatch.setattr(k3s_view.subprocess, "run", lambda *a, **k: _Proc(0, payload))
    d = client.get("/api/admin/k3s/topology").json()
    assert d["state"] == "ok" and d["nodes"][0]["name"] == "n1"


def test_k3s_topology_nonzero_is_error(client, monkeypatch):
    from sddc.admin_console.routes import k3s_view

    monkeypatch.setattr(k3s_view.subprocess, "run", lambda *a, **k: _Proc(1, "", "boom"))
    d = client.get("/api/admin/k3s/topology").json()
    assert d["state"] == "error" and "boom" in d["summary"]


def test_k3s_topology_bad_json_is_error(client, monkeypatch):
    from sddc.admin_console.routes import k3s_view

    monkeypatch.setattr(k3s_view.subprocess, "run", lambda *a, **k: _Proc(0, "not json"))
    d = client.get("/api/admin/k3s/topology").json()
    assert d["state"] == "error"


# --- update (self-update + version status + e2e health) --------------------


def test_update_status_parsed(client, monkeypatch):
    payload = '{"state":"warn","summary":"update available","by_stack":{"autosre":{"state":"behind"}}}'
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (1, payload, ""))
    d = client.get("/api/admin/update/status").json()
    assert d["state"] == "warn" and d["by_stack"]["autosre"]["state"] == "behind"


def test_update_status_bad_json_is_error(client, monkeypatch):
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (0, "not json", ""))
    d = client.get("/api/admin/update/status").json()
    assert d["state"] == "error"


def test_update_status_missing_command_is_unavailable(client, monkeypatch):
    usage = "Usage: sddc [OPTIONS] COMMAND [ARGS]...\nError: No such command 'update-status'."
    monkeypatch.setattr(probes, "run_text", lambda argv, **k: (2, "", usage))
    d = client.get("/api/admin/update/status").json()
    assert d["state"] == "none" and "unavailable" in d["text"]


def test_update_start_requires_confirm(client):
    r = client.post("/api/admin/update/start", json={})
    assert r.status_code == 400 and r.json()["error"] == "confirm_required"


def test_update_start_with_confirm_starts_job(client):
    r = client.post("/api/admin/update/start", json={"confirm": True})
    assert r.status_code == 200 and r.json()["job_id"]


def test_update_healthcheck_starts_job_no_confirm(client):
    r = client.post("/api/admin/update/healthcheck", json={})
    assert r.status_code == 200 and r.json()["job_id"]


# ── /api/admin/radio (radio ownership + serving profile) ─────────


def test_radio_requires_auth():
    # On the appliance the host gate passes, so the cookie gate is what answers:
    # exactly 401. A 403 here would mean the host gate mis-fired on gb10.
    c = TestClient(build_app(), base_url="https://testserver")
    assert c.get("/api/admin/radio").status_code == 401


def test_radio_scribe_owner_when_no_claim(client, monkeypatch, tmp_path):
    from sddc.admin_console.routes import radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    monkeypatch.setattr(radio, "scribe_ssid", lambda: "Dell Meeting 9416")
    r = client.get("/api/admin/radio")
    assert r.status_code == 200
    assert r.json() == {"owner": "scribe", "scribe_ssid": "Dell Meeting 9416"}


def test_radio_splat_owner_when_claimed(client, monkeypatch, tmp_path):
    from sddc.admin_console.routes import radio

    claim = tmp_path / "radio-claimed"
    claim.write_text("")
    monkeypatch.setattr(radio, "RADIO_CLAIM", claim)
    r = client.get("/api/admin/radio")
    assert r.status_code == 200 and r.json()["owner"] == "splat"


def test_radio_ssid_fail_open_when_pin_unreadable(client, monkeypatch, tmp_path):
    # A display string must never 500 the card: an unreadable Service Tag
    # falls back to the base profile name.
    import sddc.tools.appliance_identity as ident
    from sddc.admin_console.routes import radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    monkeypatch.setattr(ident, "express_pin", lambda *a: (_ for _ in ()).throw(RuntimeError("no tag")))
    r = client.get("/api/admin/radio")
    assert r.status_code == 200 and r.json()["scribe_ssid"] == "Dell Meeting"


# ── splat AP-toggle preconditions (server-side boundary) ─────────


def test_splat_ap_up_refused_outside_splat_mode(client, monkeypatch, tmp_path):
    # Hidden buttons are convenience; THIS is the boundary. A crafted POST
    # outside splat mode must not be able to take the Dell Meeting AP down.
    from sddc.admin_console.routes import radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    monkeypatch.setattr(radio, "scribe_ssid", lambda: "Dell Meeting 9416")
    r = client.post("/api/admin/splat/ap-up", json={"confirm": True})
    assert r.status_code == 409
    body = r.json()
    assert body["error"] == "precondition_failed"
    assert "Dell Meeting 9416" in body["detail"]


def test_splat_ap_up_allowed_when_splat_owns_radio(client, monkeypatch, tmp_path):
    from sddc.admin_console.routes import radio

    claim = tmp_path / "radio-claimed"
    claim.write_text("")
    monkeypatch.setattr(radio, "RADIO_CLAIM", claim)
    r = client.post("/api/admin/splat/ap-up", json={"confirm": True})
    assert r.status_code == 200 and r.json()["job_id"]


def test_splat_ap_down_refused_when_nothing_to_take_down(client, monkeypatch, tmp_path):
    from sddc.admin_console.routes import radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    r = client.post("/api/admin/splat/ap-down", json={"confirm": True})
    assert r.status_code == 409


def test_splat_mode_transitions_have_no_precondition(client, monkeypatch, tmp_path):
    # mode-splat / mode-scribe ARE the sanctioned transitions; they must not
    # be gated on the state they exist to change.
    from sddc.admin_console.routes import radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    r = client.post("/api/admin/splat/mode-splat", json={"confirm": True})
    assert r.status_code == 200 and r.json()["job_id"]


def test_splat_ap_down_allowed_when_field_ap_up_without_claim(client, monkeypatch, tmp_path):
    """A reboot clears the tmpfs claim but can leave the field AP raised;
    AP down must still be able to clean that up."""
    from sddc.admin_console.routes import control, radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")
    monkeypatch.setattr(control, "_field_ap_connection_active", lambda: True)
    r = client.post("/api/admin/splat/ap-down", json={"confirm": True})
    assert r.status_code == 200 and r.json()["job_id"]


def test_splat_ap_down_fail_closed_on_nmcli_error(client, monkeypatch, tmp_path):
    import subprocess as _subprocess

    from sddc.admin_console.routes import control, radio

    monkeypatch.setattr(radio, "RADIO_CLAIM", tmp_path / "absent")

    def _boom(*_a, **_k):
        raise _subprocess.SubprocessError("nmcli unavailable")

    monkeypatch.setattr(control.subprocess, "run", _boom)
    r = client.post("/api/admin/splat/ap-down", json={"confirm": True})
    assert r.status_code == 409
