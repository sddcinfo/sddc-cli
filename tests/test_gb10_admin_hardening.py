"""Tests for the GB10 admin-console unit hardening + watchdog + install order."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sddc.commands import gb10_admin


@pytest.fixture(autouse=True)
def _no_operator_box(monkeypatch):
    """Default the suite to a dev box WITHOUT the appliance operator, so the
    operator-context guard stays out of the way; the guard's own tests below
    flip these seams explicitly. Keeps the suite hermetic when it runs ON the
    GB10 (where delladmin exists and the invoking user is not delladmin)."""
    monkeypatch.setattr(gb10_admin, "_operator_exists", lambda: False)


def _recording_side_effects(monkeypatch):
    """Record every side-effect seam a guarded verb could touch."""
    calls: list[tuple] = []
    monkeypatch.setattr(gb10_admin, "_sudo", lambda *a, **k: (calls.append(("sudo", *a)), (0, ""))[1])
    for fn in ("write_unit", "daemon_reload", "restart", "systemctl", "enable_linger", "ensure_user_bus"):
        if hasattr(gb10_admin.systemd_user, fn):
            monkeypatch.setattr(
                gb10_admin.systemd_user,
                fn,
                lambda *a, _fn=fn, **k: (calls.append((_fn, *a)), (0, "", ""))[1],
            )
    return calls


def test_guarded_verbs_refuse_as_non_operator_with_zero_side_effects(monkeypatch):
    """On a box WITH the operator account, install/up/restart/watchdog refuse
    under any other user BEFORE any side effect (the 2026-07-10 duplicate
    console came from exactly such an invocation)."""
    monkeypatch.setattr(gb10_admin, "_operator_exists", lambda: True)
    monkeypatch.setattr(gb10_admin, "_invoking_user", lambda: "someuser")
    calls = _recording_side_effects(monkeypatch)
    for cmd, args in (
        (gb10_admin.install, []),
        (gb10_admin.up, []),
        (gb10_admin.restart, []),
        (gb10_admin.watchdog, []),
    ):
        result = CliRunner().invoke(cmd, args)
        assert result.exit_code != 0, f"{cmd.name} must refuse"
        assert "refused" in result.output
    assert calls == [], f"guarded verbs must not touch the system: {calls}"


def test_guard_permits_the_operator(monkeypatch):
    monkeypatch.setattr(gb10_admin, "_operator_exists", lambda: True)
    monkeypatch.setattr(gb10_admin, "_invoking_user", lambda: "delladmin")
    monkeypatch.setattr(gb10_admin.systemd_user, "systemctl", lambda *a: (0, "", ""))
    result = CliRunner().invoke(gb10_admin.up, [])
    assert result.exit_code == 0, result.output


def test_guard_absent_on_dev_boxes(monkeypatch):
    # No delladmin account -> current-user behavior everywhere.
    monkeypatch.setattr(gb10_admin, "_operator_exists", lambda: False)
    monkeypatch.setattr(gb10_admin, "_invoking_user", lambda: "somedev")
    monkeypatch.setattr(gb10_admin.systemd_user, "systemctl", lambda *a: (0, "", ""))
    result = CliRunner().invoke(gb10_admin.up, [])
    assert result.exit_code == 0, result.output


def test_cleanup_verbs_never_guarded(monkeypatch):
    """down stays open under any user so removing a duplicate is never blocked."""
    monkeypatch.setattr(gb10_admin, "_operator_exists", lambda: True)
    monkeypatch.setattr(gb10_admin, "_invoking_user", lambda: "someuser")
    monkeypatch.setattr(gb10_admin.systemd_user, "systemctl", lambda *a: (0, "", ""))
    result = CliRunner().invoke(gb10_admin.down, [])
    assert result.exit_code == 0, result.output


def test_render_unit_is_hardened():
    u = gb10_admin._render_unit()
    assert "Restart=always" in u  # recover from any exit, not just failures
    assert "RestartSec=3" in u
    assert "EnvironmentFile=-" in u  # CF creds for device listing, optional
    assert "ExecStart=" in u and "gb10 admin _serve" in u
    # Bounded shutdown so a restart can never hang on an open SSE / log-tail
    # stream (the boot-time 3.5 min outage this fixes).
    assert "TimeoutStopSec=15" in u
    assert "KillMode=mixed" in u
    assert "TimeoutStartSec=30" in u


def _calm_watchdog(monkeypatch):
    """Neutralize the boot grace + shared-cert adoption so a test exercises only
    the unreachable/health path."""
    monkeypatch.setattr(gb10_admin, "_within_boot_grace", lambda: False)
    monkeypatch.setattr(gb10_admin, "_maybe_adopt_shared_cert", lambda: False)


def test_watchdog_tolerates_transient_failures(monkeypatch, tmp_path):
    # A busy-but-alive console must NOT be killed on the first failed probe; the
    # watchdog only restarts after N consecutive failures.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: None)  # wedged
    monkeypatch.setattr(gb10_admin, "_socket_listening", lambda _p: True)  # busy, not down
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u) or (0, "", ""))
    _calm_watchdog(monkeypatch)

    for _ in range(gb10_admin._WATCHDOG_FAIL_THRESHOLD - 1):
        CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == []  # not yet restarted: under the threshold
    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == [gb10_admin._UNIT]  # threshold reached -> one restart


def test_watchdog_failure_count_resets_when_healthy(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin, "_socket_listening", lambda _p: False)
    _calm_watchdog(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u) or (0, "", ""))

    # Two failures, then a healthy tick clears the counter, so the next failures
    # start over and do not immediately trip the threshold.
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: None)
    CliRunner().invoke(gb10_admin.watchdog, [])
    CliRunner().invoke(gb10_admin.watchdog, [])
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: "gb10-admin")
    CliRunner().invoke(gb10_admin.watchdog, [])
    assert gb10_admin._read_fail_count() == 0
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: None)
    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == []  # only one failure since reset; nowhere near the threshold


def test_watchdog_leaves_cold_start_alone(monkeypatch, tmp_path):
    # Inside the boot grace the watchdog must not probe-and-kill a starting unit.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin, "_maybe_adopt_shared_cert", lambda: False)
    monkeypatch.setattr(gb10_admin, "_within_boot_grace", lambda: True)
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: None)
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u))
    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == []


def test_watchdog_noop_when_healthy(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: "gb10-admin")
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u))
    _calm_watchdog(monkeypatch)
    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == []


def test_watchdog_adopts_shared_cert_via_restart(monkeypatch, tmp_path):
    # When meeting-scribe's shared cert appears while the console serves the
    # fallback, the watchdog restarts once to adopt it.
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u) or (0, "", ""))

    from sddc.admin_console import tls

    monkeypatch.setattr(tls, "shared_cert_available", lambda: True)
    monkeypatch.setattr(tls, "shared_cert_paths", lambda: (tmp_path / "shared.pem", tmp_path / "shared.key"))
    monkeypatch.setattr(tls, "cert_fingerprint", lambda _p: "AA:BB")  # the shared leaf
    # The console is actually serving a DIFFERENT leaf on the socket -> adopt.
    monkeypatch.setattr(tls, "served_cert_fingerprint", lambda *a, **k: "CC:DD")

    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == [gb10_admin._UNIT]


def test_password_rotate_revokes_network_admin(monkeypatch, tmp_path):
    # Rotating the break-glass secret invalidates every cookie, so it must also
    # flush every network-admin grant (no IP keeps NAT + SSH after its cookie
    # dies). The old code called a non-existent SessionStore.revoke_all().
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    flushed = {"n": 0}
    from sddc.admin_console import auth, network_admin

    monkeypatch.setattr(auth, "rotate_secret", lambda: "newsecret")
    monkeypatch.setattr(network_admin, "revoke_all", lambda: flushed.__setitem__("n", flushed["n"] + 1) or True)
    r = CliRunner().invoke(gb10_admin.password, ["rotate"])
    assert r.exit_code == 0, r.output
    assert flushed["n"] == 1
    assert "newsecret" in r.output


def test_watchdog_skips_restart_when_already_on_shared_cert(monkeypatch, tmp_path):
    monkeypatch.setenv("SDDC_ADMIN_CONSOLE_DIR", str(tmp_path / "ac"))
    calls: list[str] = []
    monkeypatch.setattr(gb10_admin.systemd_user, "is_active", lambda _u: True)
    monkeypatch.setattr(gb10_admin.systemd_user, "restart", lambda u: calls.append(u))
    monkeypatch.setattr(gb10_admin, "_within_boot_grace", lambda: False)
    monkeypatch.setattr(gb10_admin, "_probe_surface", lambda _url: "gb10-admin")

    from sddc.admin_console import tls

    monkeypatch.setattr(tls, "shared_cert_available", lambda: True)
    monkeypatch.setattr(tls, "shared_cert_paths", lambda: (tmp_path / "shared.pem", tmp_path / "shared.key"))
    # The live served leaf already IS the shared one -> no restart. Regression
    # guard: a stale fallback file on disk with a DIFFERENT fingerprint must not
    # matter (the old code compared that file and flapped ~every 70s).
    monkeypatch.setattr(tls, "cert_paths", lambda: (tmp_path / "fallback.pem", tmp_path / "fallback.key"))
    monkeypatch.setattr(tls, "cert_fingerprint", lambda _p: "AA:BB")  # shared leaf
    monkeypatch.setattr(tls, "served_cert_fingerprint", lambda *a, **k: "AA:BB")

    CliRunner().invoke(gb10_admin.watchdog, [])
    assert calls == []


def test_install_enables_linger_and_bus_before_daemon_reload(monkeypatch, tmp_path):
    order: list[str] = []
    su = gb10_admin.systemd_user
    monkeypatch.setattr(su, "enable_linger", lambda: order.append("linger") or (0, "", ""))
    monkeypatch.setattr(su, "ensure_user_bus", lambda: order.append("bus") or True)
    monkeypatch.setattr(su, "linger_enabled", lambda *a: True)
    monkeypatch.setattr(su, "write_unit", lambda n, c: tmp_path / n)
    monkeypatch.setattr(su, "daemon_reload", lambda: order.append("reload") or (0, "", ""))
    monkeypatch.setattr(su, "enable_now", lambda u: order.append(f"enable_now:{u}") or (0, "", ""))
    monkeypatch.setattr(su, "systemctl", lambda *a: (0, "", ""))
    monkeypatch.setattr(gb10_admin.cf_env, "reconcile", lambda restart=True: {"written": False, "reason": "not_admin"})
    monkeypatch.setattr(gb10_admin.shutil, "which", lambda c: "/usr/bin/systemctl")
    # The nv-monitor SYSTEM unit is out of scope for the linger-ordering assertion;
    # neutralize it so the full install() does not shell out to real sudo here.
    monkeypatch.setattr(gb10_admin, "_install_nvmon_unit", lambda *a: None)

    import sddc.admin_console.auth as auth
    import sddc.admin_console.tls as tls

    monkeypatch.setattr(auth, "load_or_create_secret", lambda: "secret")
    monkeypatch.setattr(tls, "ensure_certs", lambda: (tmp_path / "c.pem", tmp_path / "k.pem"))

    r = CliRunner().invoke(gb10_admin.install, ["-q"])
    assert r.exit_code == 0, r.output
    # Linger + user bus MUST precede the first `systemctl --user` (daemon-reload).
    assert order.index("linger") < order.index("reload")
    assert order.index("bus") < order.index("reload")
