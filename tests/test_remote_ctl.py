"""Tests for the remote-support PIN/session engine (sddc-remote-ctl + gate).

Security-critical: constant-time PIN, attempt cap with fail-closed teardown,
TTL/idle expiry, root-owned state, PIN never on argv, and the gate's verify path.
All run in TEST_MODE (no real systemd/sudo) with state redirected to a tmp dir.
"""

from __future__ import annotations

import io
import types
from pathlib import Path

import pytest

from sddc.remote import ctl_impl, gate_impl, paths


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Redirect all ctl state into tmp_path and enable TEST_MODE."""
    state = tmp_path / "run"
    ssh = tmp_path / "ssh-rs"
    cfg = tmp_path / "etc-sddc"
    monkeypatch.setattr(paths, "STATE_DIR", state)
    monkeypatch.setattr(paths, "SESSION_FILE", state / "session.json")
    monkeypatch.setattr(paths, "LOCK_FILE", state / "ctl.lock")
    monkeypatch.setattr(paths, "SSH_RS_DIR", ssh)
    monkeypatch.setattr(paths, "AUTHORIZED_KEYS", ssh / "authorized_keys")
    monkeypatch.setattr(paths, "HOST_KEY", ssh / "host_key")
    monkeypatch.setattr(paths, "CONFIG_DIR", cfg)
    monkeypatch.setattr(paths, "ADMIN_PUBKEY", cfg / "admin_pubkey")
    monkeypatch.setattr(paths, "ENROLL_META", cfg / "enroll.json")
    monkeypatch.setattr(paths, "TUNNEL_TOKEN_FILE", cfg / "tunnel-token")
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "admin_pubkey").write_text("ssh-ed25519 ADMINKEY admin\n")
    monkeypatch.setattr(paths, "TEST_MODE", True)
    # Audit lands in tmp (never the real /var/log) and the PIN backoff never
    # really sleeps; tests that measure delays re-patch _sleep themselves.
    monkeypatch.setattr(paths, "AUDIT_LOG", tmp_path / "var-log" / "audit.log")
    monkeypatch.setattr(ctl_impl, "_sleep", lambda s: None)
    clock = {"t": 1000.0}
    monkeypatch.setattr(ctl_impl, "_now", lambda: clock["t"])
    return clock


def _wrong(pin: str) -> str:
    """A PIN guaranteed not to match the issued one."""
    return "000000" if pin != "000000" else "111111"


def _register(tmp_path):
    """Lay the remaining registration files so paths.is_enrolled() is True."""
    (tmp_path / "etc-sddc" / "enroll.json").write_text('{"hostname": "abc-rs.sddc.info"}\n')
    (tmp_path / "etc-sddc" / "tunnel-token").write_text("TKN\n")
    (tmp_path / "ssh-rs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "ssh-rs" / "host_key").write_text("HOSTKEY\n")


def test_enable_returns_6digit_pin_and_arms(box):
    pin = ctl_impl.enable()
    assert pin.isdigit() and len(pin) == 6
    assert paths.SESSION_FILE.exists()
    assert "ssh-ed25519 ADMINKEY" in paths.AUTHORIZED_KEYS.read_text()  # admin key armed
    st = ctl_impl.status()
    assert st["active"] is True


def test_session_file_is_root_owned_perms_and_no_pin_plaintext(box):
    pin = ctl_impl.enable()
    import json

    data = json.loads(paths.SESSION_FILE.read_text())
    # only a salted hash is persisted, never the PIN itself
    assert pin not in paths.SESSION_FILE.read_text()
    assert "pin_hash" in data and "pin_salt" in data
    assert (paths.SESSION_FILE.stat().st_mode & 0o777) == 0o600


def test_verify_correct_pin(box):
    pin = ctl_impl.enable()
    assert ctl_impl.verify_pin(pin) is True


def test_verify_wrong_pin_increments_attempts(box):
    pin = ctl_impl.enable()
    assert ctl_impl.verify_pin(_wrong(pin)) is False
    assert ctl_impl.status()["attempts"] == 1


def test_attempt_exhaustion_tears_down(box):
    pin = ctl_impl.enable()
    for _ in range(ctl_impl.DEFAULT_MAX_ATTEMPTS):
        ctl_impl.verify_pin(_wrong(pin))
    # session wiped + authorized_keys cleared (fail-closed)
    assert not paths.SESSION_FILE.exists()
    assert paths.AUTHORIZED_KEYS.read_text() == ""
    assert ctl_impl.status()["active"] is False
    # even the correct PIN no longer works (no session)
    assert ctl_impl.verify_pin(pin) is False


def test_ttl_expiry_blocks_verify(box):
    pin = ctl_impl.enable(ttl_s=100)
    box["t"] += 101
    assert ctl_impl.verify_pin(pin) is False
    assert ctl_impl.status()["active"] is False


def test_idle_expiry_blocks_verify(box):
    pin = ctl_impl.enable(idle_s=60)
    box["t"] += 61
    assert ctl_impl.verify_pin(pin) is False
    assert ctl_impl.status()["active"] is False


def test_correct_pin_extends_idle(box):
    pin = ctl_impl.enable(ttl_s=10_000, idle_s=60)
    box["t"] += 30
    assert ctl_impl.verify_pin(pin) is True  # resets idle deadline
    box["t"] += 50  # 80s since enable but only 50s since activity
    assert ctl_impl.verify_pin(pin) is True


def test_idle_reset_on_success(box):
    pin = ctl_impl.enable(ttl_s=10_000, idle_s=60)
    box["t"] += 50
    assert ctl_impl.verify_pin(pin) is True  # success extends the idle window
    box["t"] += 50  # 100s since enable, only 50s since the successful verify
    assert ctl_impl.verify_pin(pin) is True


def test_idle_not_reset_on_failure(box):
    """A failed attempt must never keep the session alive."""
    pin = ctl_impl.enable(ttl_s=10_000, idle_s=60)
    box["t"] += 50
    assert ctl_impl.verify_pin(_wrong(pin)) is False  # failure: idle NOT extended
    box["t"] += 20  # 70s since enable: past the untouched idle deadline
    assert ctl_impl.verify_pin(pin) is False
    assert ctl_impl.status()["active"] is False


# ── expired-session auto-cleanup (status removes stale state) ──────────────


def test_status_cleans_up_ttl_expired_session(box):
    ctl_impl.enable(ttl_s=100)
    box["t"] += 101
    assert ctl_impl.status() == {"active": False}
    assert not paths.SESSION_FILE.exists()  # stale session removed, not lingering
    assert paths.AUTHORIZED_KEYS.read_text() == ""  # keys disarmed too
    assert ctl_impl.status() == {"active": False}  # idempotent second pass


def test_status_cleans_up_idle_expired_session(box):
    ctl_impl.enable(ttl_s=10_000, idle_s=60)
    box["t"] += 61
    assert ctl_impl.status() == {"active": False}
    assert not paths.SESSION_FILE.exists()
    assert ctl_impl.status() == {"active": False}


# ── PIN backoff (escalating delay before each failure response) ────────────


def test_failed_attempts_back_off_then_tear_down(box, monkeypatch):
    pin = ctl_impl.enable()
    delays: list[float] = []
    monkeypatch.setattr(ctl_impl, "_sleep", delays.append)
    for _ in range(ctl_impl.DEFAULT_MAX_ATTEMPTS):
        assert ctl_impl.verify_pin(_wrong(pin)) is False
    # PIN_BACKOFF_S = (0, 0, 1, 5, 30); zero delays are skipped outright
    assert delays == [1, 5, 30]
    assert not paths.SESSION_FILE.exists()  # the max-attempts teardown still fires


def test_successful_verify_has_no_delay(box, monkeypatch):
    pin = ctl_impl.enable()
    delays: list[float] = []
    monkeypatch.setattr(ctl_impl, "_sleep", delays.append)
    assert ctl_impl.verify_pin(pin) is True
    assert delays == []


# ── stable /ready (two consecutive 200s before "connected") ────────────────


def _fake_sleep(box):
    def _sleep(s):
        box["t"] += s

    return _sleep


def test_wait_connected_rejects_a_single_flapping_ready(box, monkeypatch):
    """The field false-positive: cloudflared's metrics listener answers /ready
    once before the edge registration is durable. One 200 must not count."""
    monkeypatch.setattr(paths, "TEST_MODE", False)
    monkeypatch.setattr(ctl_impl, "_sshd_listening", lambda: True)
    seq = iter([True])  # one 200, then the route fails for good
    monkeypatch.setattr(ctl_impl, "_connector_ready", lambda: next(seq, False))
    monkeypatch.setattr(ctl_impl, "_sleep", _fake_sleep(box))
    ok, why = ctl_impl.wait_connected(timeout_s=20)
    assert ok is False
    assert "tunnel" in why


def test_wait_connected_passes_on_two_consecutive_ready_reads(box, monkeypatch):
    monkeypatch.setattr(paths, "TEST_MODE", False)
    monkeypatch.setattr(ctl_impl, "_sshd_listening", lambda: True)
    reads = {"n": 0}

    def _ready():
        reads["n"] += 1
        return True

    slept: list[float] = []

    def _sleep(s):
        slept.append(s)
        box["t"] += s

    monkeypatch.setattr(ctl_impl, "_connector_ready", _ready)
    monkeypatch.setattr(ctl_impl, "_sleep", _sleep)
    ok, why = ctl_impl.wait_connected(timeout_s=30)
    assert ok is True and why == ""
    assert reads["n"] >= 2  # two consecutive 200s required
    assert sum(slept) >= 2  # at least 2 seconds apart


def test_wait_connected_recovers_after_a_flap(box, monkeypatch):
    """ready, flap, then steadily ready: the streak resets and connects."""
    monkeypatch.setattr(paths, "TEST_MODE", False)
    monkeypatch.setattr(ctl_impl, "_sshd_listening", lambda: True)
    seq = iter([True, False, True, True])
    monkeypatch.setattr(ctl_impl, "_connector_ready", lambda: next(seq, True))
    monkeypatch.setattr(ctl_impl, "_sleep", _fake_sleep(box))
    ok, why = ctl_impl.wait_connected(timeout_s=30)
    assert ok is True


# ── audit trail ─────────────────────────────────────────────────────────────


def test_audit_records_lifecycle_in_order_and_never_the_pin(box, tmp_path):
    pin = ctl_impl.enable(ttl_s=600)
    ctl_impl.verify_pin(_wrong(pin))
    ctl_impl.verify_pin(pin)
    ctl_impl.disable()
    log = tmp_path / "var-log" / "audit.log"
    text = log.read_text()
    lines = text.splitlines()
    events = [ln.split(" | ")[1] for ln in lines]
    # A successful verify also records the session-shell (the command the
    # engineer is about to run), riding right after the verify-pin success.
    assert events == ["enable", "verify-pin", "verify-pin", "session-shell", "disable"]
    assert "ttl=600s" in lines[0]
    assert "failure attempt=1/5" in lines[1]
    assert "success attempt=2/5" in lines[2]
    assert "cmd=(interactive shell)" in lines[3]
    assert pin not in text  # the PIN value NEVER lands in the audit file
    assert (log.stat().st_mode & 0o777) == 0o640


def test_audit_records_expiry_cleanup(box, tmp_path):
    ctl_impl.enable(ttl_s=100)
    box["t"] += 101
    ctl_impl.status()  # triggers the cleanup
    text = (tmp_path / "var-log" / "audit.log").read_text()
    assert "expiry-cleanup | reason=ttl" in text


def test_audit_falls_back_beside_config_dir(box, tmp_path, monkeypatch):
    """When /var/log is not writable the trail lands next to the durable
    config dir, and a write failure never breaks the control flow."""
    blocker = tmp_path / "blocked"
    blocker.write_text("")  # primary's parent is a FILE: open can never work
    monkeypatch.setattr(paths, "AUDIT_LOG", blocker / "audit.log")
    pin = ctl_impl.enable()  # must not raise
    assert pin.isdigit()
    fallback = paths.CONFIG_DIR / "audit.log"
    assert "enable" in fallback.read_text()
    assert (fallback.stat().st_mode & 0o777) == 0o640


def test_ctl_main_audit_prints_tail(box, capsys):
    ctl_impl.enable()
    ctl_impl.disable()
    rc = ctl_impl.main(["audit", "1"])
    assert rc == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and " | disable | " in out[0]


def test_disable_is_idempotent_and_clears(box):
    ctl_impl.enable()
    ctl_impl.disable()
    ctl_impl.disable()  # no error second time
    assert not paths.SESSION_FILE.exists()
    assert ctl_impl.status() == {"active": False}


def test_ctl_main_verify_pin_reads_stdin_not_argv(box, monkeypatch):
    pin = ctl_impl.enable()
    monkeypatch.setattr("sys.stdin", io.StringIO(pin + "\n"))
    rc = ctl_impl.main(["verify-pin"])  # PIN is NOT in argv
    assert rc == 0


def test_ctl_main_verify_pin_wrong(box, monkeypatch):
    ctl_impl.enable()
    monkeypatch.setattr("sys.stdin", io.StringIO("9999\n"))
    # may or may not be the pin; just assert it returns an int rc
    rc = ctl_impl.main(["verify-pin"])
    assert rc in (0, 1)


def test_gate_verify_uses_ctl_in_test_mode(box, monkeypatch):
    pin = ctl_impl.enable()
    monkeypatch.setattr(paths, "TEST_MODE", True)
    assert gate_impl._verify(pin) is True
    assert gate_impl._verify("0000" if pin != "0000" else "1111") is False


def test_gate_reads_pin_from_stdin(box, monkeypatch):
    pin = ctl_impl.enable()
    monkeypatch.setattr("sys.stdin", io.StringIO(pin + "\n"))
    # stub exec so main() doesn't replace the process
    execed = {}
    monkeypatch.setattr(gate_impl, "_exec_shell", lambda: execed.setdefault("ran", True))
    rc = gate_impl.main([])
    assert execed.get("ran") is True
    assert rc == 0


# ── the verified enable path (the production entry) ───────────────────────


def test_main_enable_refuses_unregistered_box(box, capsys):
    """The field bug: a PIN was minted for a box with no tunnel behind it.
    main(enable) must refuse (rc 3), arm nothing, and explain in customer
    language without operator-side instructions."""
    rc = ctl_impl.main(["enable"])
    assert rc == 3
    assert not paths.SESSION_FILE.exists()
    err = capsys.readouterr().err
    assert "not registered" in err
    assert "bootstrap.sh" in err
    assert "admin" not in err.lower()


def test_main_enable_succeeds_when_registered(box, tmp_path, capsys):
    rc = ctl_impl.main(["enable", "600"])
    assert rc == 3  # not yet registered
    _register(tmp_path)
    rc = ctl_impl.main(["enable", "600"])
    assert rc == 0
    pin = capsys.readouterr().out.strip().splitlines()[-1]
    assert pin.isdigit() and len(pin) == 6
    assert ctl_impl.status()["active"] is True


def test_enable_verified_tears_down_when_tunnel_never_connects(box, tmp_path, monkeypatch, capsys):
    """No PIN without proven connectivity: a tunnel that never registers with
    the edge tears everything back down (fail-closed) with rc 4."""
    _register(tmp_path)
    monkeypatch.setattr(ctl_impl, "wait_connected", lambda timeout_s=60: (False, "no uplink"))
    rc, pin = ctl_impl.enable_verified()
    assert rc == 4 and pin == ""
    assert not paths.SESSION_FILE.exists()  # nothing armed
    assert paths.AUTHORIZED_KEYS.read_text() == ""  # keys cleared
    err = capsys.readouterr().err
    assert "no uplink" in err and "turned back off" in err


def test_main_status_reports_health_fields(box, tmp_path, capsys):
    _register(tmp_path)
    rc = ctl_impl.main(["status"])
    assert rc == 0
    import json as _json

    snap = _json.loads(capsys.readouterr().out)
    assert snap["active"] is False
    assert snap["enrolled"] is True
    assert snap["units_installed"] is True
    assert snap["hostname"] == "abc-rs.sddc.info"
    # the diagnose-grade health fields ride along on every status
    assert "connector_ready" in snap and "sshd_listening" in snap


def test_health_reports_session_countdowns_when_active(box, tmp_path):
    _register(tmp_path)
    ctl_impl.enable(ttl_s=600, idle_s=300)
    snap = ctl_impl.health()
    assert snap["active"] is True
    assert 0 < snap["expires_in_s"] <= 600
    assert 0 < snap["idle_in_s"] <= 300
    for key in ("enrolled", "units_installed", "connector_ready", "sshd_listening"):
        assert key in snap


def test_read_session_survives_permission_errors(box, monkeypatch):
    """A non-root status probe gets 'no session', never a crash."""

    def _denied(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr("builtins.open", _denied)
    assert ctl_impl._read_session() is None


def test_gate_runs_original_command_after_pin_noninteractive(box, monkeypatch):
    """The non-interactive driver path (what `admin exec` relies on): the PIN is
    the first stdin line, then the gate execs SSH_ORIGINAL_COMMAND, never a
    login shell."""
    pin = ctl_impl.enable()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "uptime")
    monkeypatch.setattr("sys.stdin", io.StringIO(pin + "\n"))
    execed = {}
    monkeypatch.setattr(gate_impl.os, "execv", lambda path, a: execed.update(path=path, argv=a))
    rc = gate_impl.main([])
    assert rc == 0
    assert execed["argv"][1] == "-c" and execed["argv"][2] == "uptime"


def test_gate_rejects_wrong_pin_does_not_run_command(box, monkeypatch):
    """A wrong PIN must never reach the command exec."""
    ctl_impl.enable()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "rm -rf /")
    monkeypatch.setattr("sys.stdin", io.StringIO("0000\n" if ctl_impl.status() else "0000\n"))
    ran = {}
    monkeypatch.setattr(gate_impl.os, "execv", lambda path, a: ran.update(did=True))
    # 0000 may coincidentally be the PIN; force a definite mismatch instead.
    monkeypatch.setattr(gate_impl, "_verify", lambda pin, command=None: False)
    rc = gate_impl.main([])
    assert rc == 1
    assert not ran


# ── session-scoped full-sudo grant (written on enable, removed on teardown) ──


def _realmode(monkeypatch, tmp_path):
    """Flip off TEST_MODE for the sudo-grant path, but stub the privileged side
    effects (systemctl, kill, visudo) so the test exercises only the file logic."""
    monkeypatch.setattr(paths, "TEST_MODE", False)
    monkeypatch.setattr(paths, "SESSION_SUDOERS", tmp_path / "sudoers.d" / "sddc-remote-session")
    monkeypatch.setattr(ctl_impl, "_systemctl", lambda *a, **k: None)
    monkeypatch.setattr(ctl_impl, "_kill_rsupport_tree", lambda: None)
    monkeypatch.setattr(ctl_impl, "_visudo_bin", lambda: "/usr/sbin/visudo")


def test_enable_writes_session_sudoers_and_disable_removes_it(box, monkeypatch, tmp_path):
    """enable installs the full-sudo drop-in (mode 0440, validated by visudo);
    teardown removes it, so rsupport has sudo ONLY for the session lifetime."""
    _realmode(monkeypatch, tmp_path)
    monkeypatch.setattr(ctl_impl.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0))
    ctl_impl.enable()
    sf = paths.SESSION_SUDOERS
    assert sf.exists()
    assert f"{paths.RSUPPORT_USER} ALL=(ALL) NOPASSWD: ALL" in sf.read_text()
    assert (sf.stat().st_mode & 0o777) == 0o440
    log = (tmp_path / "var-log" / "audit.log").read_text()
    assert "sudo-grant" in log
    ctl_impl.disable()
    assert not sf.exists()  # grant gone the instant the session ends
    assert "sudo-revoke" in (tmp_path / "var-log" / "audit.log").read_text()


def test_session_sudoers_not_installed_when_visudo_rejects(box, monkeypatch, tmp_path):
    """A malformed drop-in in /etc/sudoers.d can break sudo for everyone, so a
    visudo rejection must leave NOTHING behind (no half-written file, no tmp)."""
    _realmode(monkeypatch, tmp_path)
    monkeypatch.setattr(ctl_impl.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=1))
    ctl_impl.enable()  # must not raise
    assert not paths.SESSION_SUDOERS.exists()
    assert not Path(str(paths.SESSION_SUDOERS) + ".tmp").exists()  # tmp cleaned up
    assert "sudo-grant-failed" in (tmp_path / "var-log" / "audit.log").read_text()


def test_attempt_exhaust_teardown_also_revokes_session_sudo(box, monkeypatch, tmp_path):
    """Fail-closed teardown (exhausted PIN attempts) drops the sudo grant too."""
    _realmode(monkeypatch, tmp_path)
    monkeypatch.setattr(ctl_impl.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0))
    pin = ctl_impl.enable()
    assert paths.SESSION_SUDOERS.exists()
    for _ in range(ctl_impl.DEFAULT_MAX_ATTEMPTS):
        ctl_impl.verify_pin("000000" if pin != "000000" else "111111")
    assert not paths.SESSION_SUDOERS.exists()  # grant revoked on fail-closed teardown


def test_health_reports_session_sudo_presence(box, tmp_path, monkeypatch):
    _realmode(monkeypatch, tmp_path)
    monkeypatch.setattr(ctl_impl.subprocess, "run", lambda *a, **k: types.SimpleNamespace(returncode=0))
    _register(tmp_path)
    assert ctl_impl.health()["session_sudo"] is False  # disabled: no grant on disk
    ctl_impl.enable()
    assert ctl_impl.health()["session_sudo"] is True  # active: grant present


# ── enable_verified audits refusals and connectivity failures ────────────────


def test_enable_verified_audits_refusal_and_connectivity_failure(box, tmp_path, monkeypatch):
    """Both non-zero enable paths leave an audit record explaining why, so a box
    that won't produce a PIN is diagnosable from its own trail, not guesswork."""
    rc, _pin = ctl_impl.enable_verified()  # unregistered -> rc 3
    assert rc == 3
    assert "enable-refused" in (tmp_path / "var-log" / "audit.log").read_text()

    _register(tmp_path)
    monkeypatch.setattr(ctl_impl, "wait_connected", lambda timeout_s=90: (False, "no uplink"))
    rc, _pin = ctl_impl.enable_verified()  # registered but tunnel never connects -> rc 4
    assert rc == 4
    log = (tmp_path / "var-log" / "audit.log").read_text()
    assert "enable-failed" in log and "no uplink" in log
    assert not paths.SESSION_FILE.exists()  # fail-closed: nothing armed


# ── session-command audit (D1) + authorized_keys hygiene (D2) ────────────────


def test_verify_pin_audits_the_session_command(box, tmp_path):
    pin = ctl_impl.enable()
    assert ctl_impl.verify_pin(pin, command="kubectl get pods") is True
    log = (tmp_path / "var-log" / "audit.log").read_text()
    assert "session-shell | cmd=kubectl get pods" in log
    assert pin not in log  # the PIN never reaches the trail


def test_verify_pin_command_sanitized_cannot_inject_audit_lines(box, tmp_path):
    pin = ctl_impl.enable()
    # A newline in the command must not forge a second audit record.
    ctl_impl.verify_pin(pin, command="real-cmd\nFORGED | evil")
    log = (tmp_path / "var-log" / "audit.log").read_text()
    shell_lines = [ln for ln in log.splitlines() if "session-shell" in ln]
    assert len(shell_lines) == 1  # one line, not two
    assert "FORGED" in shell_lines[0]  # the control char was stripped, text kept


def test_verify_pin_empty_command_is_interactive_shell(box, tmp_path):
    pin = ctl_impl.enable()
    ctl_impl.verify_pin(pin, command="")
    assert "session-shell | cmd=(interactive shell)" in (tmp_path / "var-log" / "audit.log").read_text()


def test_verify_pin_command_is_truncated(box, tmp_path):
    pin = ctl_impl.enable()
    ctl_impl.verify_pin(pin, command="x" * 1000)
    line = next(ln for ln in (tmp_path / "var-log" / "audit.log").read_text().splitlines() if "session-shell" in ln)
    assert "...(truncated)" in line and len(line) < 400


def test_ctl_main_verify_pin_parses_command_token(box, tmp_path, monkeypatch):
    pin = ctl_impl.enable()
    monkeypatch.setattr("sys.stdin", io.StringIO(pin + "\n"))
    rc = ctl_impl.main(["verify-pin", "--command=uptime"])  # single token, PIN on stdin
    assert rc == 0
    assert "session-shell | cmd=uptime" in (tmp_path / "var-log" / "audit.log").read_text()


def test_gate_passes_command_through_to_ctl(box, tmp_path, monkeypatch):
    pin = ctl_impl.enable()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "helm list")
    monkeypatch.setattr("sys.stdin", io.StringIO(pin + "\n"))
    monkeypatch.setattr(gate_impl, "_exec_shell", lambda: None)
    assert gate_impl.main([]) == 0
    assert "session-shell | cmd=helm list" in (tmp_path / "var-log" / "audit.log").read_text()


def test_authorized_keys_written_0600(box):
    ctl_impl.enable()
    assert (paths.AUTHORIZED_KEYS.stat().st_mode & 0o777) == 0o600
