"""Tests for the remote-support fortifications on the command side.

Covers the onboarding retry policy (transient 5xx/network retried with plain
customer wording, 4xx permanent), automatic crash recovery of a half-onboarded
box through the Worker's signed-recovery path, the `support diagnose` deep
check, and the `support audit` trail verb. All run in TEST_MODE with every
box-side path redirected into tmp.
"""

from __future__ import annotations

import io
import json
import subprocess
import types
import urllib.error

import pytest

from sddc.remote import paths


@pytest.fixture
def support_box(tmp_path, monkeypatch):
    """Redirect every box-side path into tmp_path (TEST_MODE on)."""
    cfg = tmp_path / "cfg"
    ssh = tmp_path / "ssh"
    monkeypatch.setattr(paths, "TEST_MODE", True)
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "ENROLL_META", cfg / "enroll.json")
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", cfg / "tunnel-token")
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", cfg / "admin_pubkey")
    monkeypatch.setattr(paths, "ROLE_FILE", cfg / "role")
    monkeypatch.setattr(paths, "PENDING_BUNDLE", cfg / "pending-bundle.json")
    monkeypatch.setattr(paths, "STATE_DIR", tmp_path / "run")
    monkeypatch.setattr(paths, "SESSION_FILE", tmp_path / "run" / "session.json")
    monkeypatch.setattr(paths, "LOCK_FILE", tmp_path / "run" / "ctl.lock")
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    monkeypatch.setattr(paths, "HOST_CERT", ssh / "host_key-cert.pub")
    monkeypatch.setattr(paths, "AUTHORIZED_KEYS", ssh / "authorized_keys")
    monkeypatch.setattr(paths, "LIB_DIR", tmp_path / "lib")
    monkeypatch.setattr(paths, "AUDIT_LOG", tmp_path / "var-log" / "audit.log")
    return cfg, ssh


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _ok_payload() -> bytes:
    return json.dumps(
        {
            "ok": True,
            "hostname": "abc123-rs.sddc.info",
            "tunnel_id": "tid",
            "tunnel_token": "tok",
            "admin_pubkey": "ssh-ed25519 AAAAadmin",
        }
    ).encode()


def _http_error(req, code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(req.full_url, code, "err", {}, io.BytesIO(b"{}"))


# ── onboarding retry policy ─────────────────────────────────────────────────


def test_onboard_retries_transient_5xx_then_succeeds(support_box, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    from sddc.commands import remote as rcmd

    cfg, _ssh = support_box
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")
    slept: list[float] = []
    monkeypatch.setattr(rcmd.time, "sleep", slept.append)
    calls = {"n": 0}

    def _flaky(req, timeout=None):
        calls["n"] += 1
        assert req.get_header("User-agent") == rcmd.ONBOARD_USER_AGENT  # CF blocks Python-urllib
        if calls["n"] <= 2:
            raise _http_error(req, 503)
        return _Resp(_ok_payload())

    monkeypatch.setattr("urllib.request.urlopen", _flaky)
    assert rcmd._onboard_box() == 0
    assert calls["n"] == 3
    assert slept == [2, 5]  # 0/2/5 backoff between the three attempts
    assert paths.is_enrolled()
    out = capsys.readouterr().out
    assert "trying again in 2 seconds" in out and "trying again in 5 seconds" in out


def test_onboard_409_is_permanent_never_retried(support_box, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    from sddc.commands import remote as rcmd

    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")
    slept: list[float] = []
    monkeypatch.setattr(rcmd.time, "sleep", slept.append)
    calls = {"n": 0}

    def _conflict(req, timeout=None):
        calls["n"] += 1
        raise _http_error(req, 409)

    monkeypatch.setattr("urllib.request.urlopen", _conflict)
    assert rcmd._onboard_box() == 1
    assert calls["n"] == 1  # exactly one POST: a 409 is a definitive answer
    assert slept == []
    assert "support contact" in capsys.readouterr().out


def test_onboard_gives_up_after_three_network_failures(support_box, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    from sddc.commands import remote as rcmd

    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")
    monkeypatch.setattr(rcmd.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def _down(req, timeout=None):
        calls["n"] += 1
        raise urllib.error.URLError("dns failure")

    monkeypatch.setattr("urllib.request.urlopen", _down)
    assert rcmd._onboard_box() == 1
    assert calls["n"] == 3
    assert "unreachable" in capsys.readouterr().out


# ── crash recovery of a half-onboarded box ──────────────────────────────────


def test_half_onboarded_box_recovers_without_manual_deregister(support_box, monkeypatch, capsys):
    """Crash after the host key persisted but before the bundle landed: the
    re-run must heal through the Worker's signed-recovery path, not die on the
    already_registered 409."""
    pytest.importorskip("cryptography")
    from sddc.commands import remote as rcmd

    _cfg, ssh = support_box
    ssh.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(paths.HOST_KEY), "-N", "", "-C", "crash"],
        check=True,
        capture_output=True,
    )
    assert not paths.is_enrolled()  # the half state
    monkeypatch.setattr(rcmd, "_safe_service_tag", lambda: "abc123")

    def _worker(req, timeout=None):
        body = json.loads(req.data.decode())
        if "recover" not in body:
            raise _http_error(req, 409)  # write-once unless proof of possession
        payload = json.loads(_ok_payload())
        payload["recovered"] = True
        return _Resp(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", _worker)
    assert rcmd._onboard_box() == 0
    assert paths.is_enrolled()
    assert "recovered this device's existing registration" in capsys.readouterr().out


def test_support_bootstrap_announces_half_onboarded_recovery(support_box, monkeypatch, tmp_path):
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import connector as conn

    cfg, _ssh = support_box
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "tunnel-token").write_text("TKN\n")  # token down, enrollment incomplete
    monkeypatch.setattr(rcmd, "_load_creds", lambda: None)
    monkeypatch.setattr(conn, "install_engine", lambda: None)
    healed = {}
    monkeypatch.setattr(rcmd, "_self_onboard_via_worker", lambda: healed.setdefault("ran", True))

    res = CliRunner().invoke(rcmd.remote, ["bootstrap", "--role", "support"])
    assert res.exit_code == 0, res.output
    assert "did not finish; recovering" in res.output
    assert healed.get("ran") is True


# ── diagnose + audit verbs ──────────────────────────────────────────────────


def test_support_diagnose_reports_units_probes_and_journal(support_box, monkeypatch):
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import ctl_impl

    def _fake_run(argv, **kwargs):
        if argv[0] == "systemctl":
            return types.SimpleNamespace(returncode=3, stdout="inactive\n", stderr="")
        if argv[0] == "journalctl":
            return types.SimpleNamespace(returncode=0, stdout="jline one\njline two\n", stderr="")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rcmd.subprocess, "run", _fake_run)
    monkeypatch.setattr(ctl_impl, "_connector_ready", lambda: False)
    monkeypatch.setattr(ctl_impl, "_sshd_listening", lambda: False)

    res = CliRunner().invoke(rcmd.remote, ["support", "diagnose"])
    assert res.exit_code == 0, res.output
    assert "enrolled: NO" in res.output
    assert f"unit {paths.CONNECTOR_UNIT}: inactive" in res.output
    assert "jline two" in res.output  # journal tail surfaces on the failure path
    assert "connector /ready" in res.output and "not responding" in res.output
    assert f"support sshd port {paths.SUPPORT_SSHD_PORT}: NOT listening" in res.output
    assert '"active": false' in res.output  # session snapshot rides along


def test_support_audit_cli_prints_trail_without_pin(support_box, tmp_path):
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd
    from sddc.remote import ctl_impl

    pin = ctl_impl.enable()
    ctl_impl.disable()
    res = CliRunner().invoke(rcmd.remote, ["support", "audit", "-n", "10"])
    assert res.exit_code == 0, res.output
    assert " | enable | " in res.output and " | disable | " in res.output
    assert pin not in res.output  # the PIN value never reaches the trail


def test_support_audit_cli_empty_trail(support_box):
    from click.testing import CliRunner

    from sddc.commands import remote as rcmd

    res = CliRunner().invoke(rcmd.remote, ["support", "audit"])
    assert res.exit_code == 0, res.output
    assert "(no audit records yet)" in res.output


# --- unit-template render contract (field failure 2026-06-12) -------------


def test_connector_unit_renders_clean_argv():
    """A field unit (2026-06-12) shipped with an ExecStart that carried
    a stray bracketed token, so cloudflared printed help and exited. Lock the
    rendered ExecStart to exactly the expected argv shape."""
    from sddc.remote import connector, paths

    body = connector.render_connector_unit()
    exec_line = next(line for line in body.splitlines() if line.startswith("ExecStart="))
    assert "[" not in exec_line and "]" not in exec_line
    assert "{" not in exec_line and "}" not in exec_line, "unrendered placeholder"
    argv = exec_line.removeprefix("ExecStart=").split()
    # --metrics is a TUNNEL-level option: it MUST come between `tunnel` and
    # `run`. Placed after `run`, cloudflared rejects it ("flag provided but not
    # defined: -metrics") and crashloops the connector (field failure
    # 2026-06-12). --token-file is a `run` subcommand option, so it stays after.
    # --protocol http2 --edge-ip-version 4: HTTP/2-over-TCP/IPv4 edge dial so the
    # connector registers reliably when its outbound rides an active wgcf WARP
    # tunnel (default QUIC/UDP over WireGuard is flaky; validated 2026-06-30).
    # Like --metrics, these are TUNNEL-level options, so they sit between
    # `tunnel` and `run`.
    assert argv == [
        "/usr/bin/cloudflared",
        "--no-autoupdate",
        "tunnel",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--metrics",
        paths.CONNECTOR_METRICS_ADDR,
        "run",
        "--token-file",
        str(paths.TUNNEL_TOKEN_FILE),
    ]
    # guard the exact ordering invariant the field bug violated
    assert argv.index("--metrics") < argv.index("run") < argv.index("--token-file")
    assert argv.index("tunnel") < argv.index("--protocol") < argv.index("run")


def test_sshd_unit_creates_run_sshd_and_bounds_restarts():
    """sshd needs /run/sshd (privilege separation); the standalone unit must
    create it itself (RuntimeDirectory) instead of assuming ssh.service ran,
    and both units must stop crashlooping after a bounded number of restarts."""
    from sddc.remote import connector

    sshd = connector.render_support_sshd_unit()
    assert "RuntimeDirectory=sshd" in sshd
    assert "RuntimeDirectoryMode=0755" in sshd
    for body in (sshd, connector.render_connector_unit()):
        assert "StartLimitIntervalSec=" in body
        assert "StartLimitBurst=" in body
        assert "{" not in body and "}" not in body, "unrendered placeholder"


def test_sshd_unit_self_heals_perms_and_validates_config():
    """The two other classic 'sshd won't start' causes are pre-empted: a
    tolerant chmod heals a drifted host-key mode, and `sshd -t` validates the
    config so a syntax error is one journal line, not a crashloop."""
    from sddc.remote import connector, paths

    sshd = connector.render_support_sshd_unit()
    assert f"ExecStartPre=-/bin/chmod 600 {paths.HOST_KEY}" in sshd
    assert f"ExecStartPre=/usr/sbin/sshd -t -f {paths.SSHD_DROPIN}" in sshd
    # the tolerant chmod (leading `-`) must come before the strict validate
    assert sshd.index("chmod 600") < sshd.index("sshd -t")


def test_box_setup_unlocks_the_rsupport_account():
    """useradd leaves rsupport LOCKED (`!`); the support sshd runs UsePAM no, so
    sshd refuses a locked account even for pubkey auth (real-box failure
    2026-06-12: "account is locked" -> Permission denied (publickey)). box-setup
    must unlock it to a no-password (`*`) state, after the useradd."""
    import inspect

    from sddc.commands import remote as rcmd

    src = inspect.getsource(rcmd._install_box_system)
    assert "useradd" in src
    assert '"usermod", "-p", "*"' in src
    assert src.index("useradd") < src.index("usermod")  # unlock what useradd made


def test_connector_unit_guards_empty_token():
    """A missing/empty tunnel token crashloops cloudflared; the unit refuses to
    launch without a non-empty token instead (a re-bootstrap re-fetches it)."""
    from sddc.remote import connector, paths

    body = connector.render_connector_unit()
    assert f"ExecStartPre=/usr/bin/test -s {paths.TUNNEL_TOKEN_FILE}" in body
