"""Tests for `sddc gl ntp` (GL-BE10000 chrony NTP configuration).

The SSH layer (`gl_router._run`) and the settle sleeps are mocked, so the
suite runs anywhere without touching a real router.
"""

from __future__ import annotations

from unittest import mock

from click.testing import CliRunner

from sddc.cli import cli
from sddc.tools import gl_router

# ── samples captured from a live GL-BE10000 (firmware 4.8.4) ─────────────

TRACKING_SYNCED = """\
Reference ID    : A29FC87B (time.cloudflare.com)
Stratum         : 4
Ref time (UTC)  : Mon May 25 08:23:40 2026
System time     : 0.000000000 seconds fast of NTP time
Last offset     : -1373.485107422 seconds
RMS offset      : 0.000000000 seconds
Frequency       : 0.000 ppm slow
Root delay      : 0.117420241 seconds
Root dispersion : 0.264838606 seconds
Update interval : 0.0 seconds
Leap status     : Normal
"""

TRACKING_UNSYNCED = """\
Reference ID    : 00000000 ()
Stratum         : 0
System time     : 0.000000000 seconds fast of NTP time
Last offset     : +0.000000000 seconds
Leap status     : Not synchronised
"""

SOURCES_SYNCED = """\
MS Name/IP address         Stratum Poll Reach LastRx Last sample
===============================================================================
^? 162.159.200.1                 3   6    15     2   +470ms[ -1373s] +/-  531ms
^* 162.159.200.123               3   6    51     0    -44ns[ -1373s] +/-   59ms
"""

SOURCES_UNSYNCED = """\
MS Name/IP address         Stratum Poll Reach LastRx Last sample
===============================================================================
^? 162.159.200.1                 0  10     0     -     +0ns[   +0ns] +/-    0ns
^? 162.159.200.123               0  10     0     -     +0ns[   +0ns] +/-    0ns
"""


# ── parser unit tests ────────────────────────────────────────────────────


def test_parse_tracking_synced():
    t = gl_router.parse_tracking(TRACKING_SYNCED)
    assert t["synchronised"] is True
    assert t["reference_id"] == "A29FC87B (time.cloudflare.com)"
    assert t["stratum"] == 4
    assert t["last_offset"] == "-1373.485107422 seconds"


def test_parse_tracking_unsynced():
    t = gl_router.parse_tracking(TRACKING_UNSYNCED)
    assert t["synchronised"] is False
    assert t["stratum"] == 0


def test_parse_sources_selects_starred():
    rows = gl_router.parse_sources(SOURCES_SYNCED)
    assert len(rows) == 2  # header/separator lines are skipped
    selected = [r for r in rows if r["selected"]]
    assert len(selected) == 1
    assert selected[0]["name"] == "162.159.200.123"
    assert selected[0]["reach"] == "51"
    assert selected[0]["stratum"] == 3


def test_parse_sources_none_selected_when_unreachable():
    rows = gl_router.parse_sources(SOURCES_UNSYNCED)
    assert rows and all(r["reach"] == "0" for r in rows)
    assert not any(r["selected"] for r in rows)


# ── orchestration tests (SSH + sleeps mocked) ────────────────────────────


def _fake_run_factory(tracking, sources, recorder):
    def fake_run(host, user, key, cmd, *, check=True, timeout=45):
        recorder.append(cmd)
        if "chronyc tracking" in cmd:
            return tracking
        if "chronyc -n sources" in cmd:
            return sources
        if "makestep" in cmd:
            return "200 OK"
        return ""  # the uci set/commit/restart script

    return fake_run


def test_configure_ntp_plain_exclusive_applies_and_verifies():
    cmds = []
    with (
        mock.patch.object(
            gl_router,
            "_run",
            side_effect=_fake_run_factory(TRACKING_SYNCED, SOURCES_SYNCED, cmds),
        ),
        mock.patch.object(gl_router.time, "sleep"),
    ):
        status = gl_router.configure_ntp(
            "192.168.8.1",
            "root",
            "/key",
            "time.cloudflare.com",
            plain=True,
            exclusive=True,
        )

    assert status["synchronised"] is True
    assert status["server"] == "time.cloudflare.com"
    assert status["mode"] == "plain-ntp"
    assert status["exclusive"] is True
    # The reconfigure script ran: target server, plain NTP, restart, makestep.
    set_cmd = next(c for c in cmds if "uci set" in c and "chronyd restart" in c)
    assert "time.cloudflare.com" in set_cmd
    assert any("makestep" in c for c in cmds)


def test_configure_ntp_nts_mode_sets_flag():
    cmds = []
    with (
        mock.patch.object(
            gl_router,
            "_run",
            side_effect=_fake_run_factory(TRACKING_SYNCED, SOURCES_SYNCED, cmds),
        ),
        mock.patch.object(gl_router.time, "sleep"),
    ):
        status = gl_router.configure_ntp(
            "192.168.8.1",
            "root",
            "/key",
            "time.cloudflare.com",
            plain=False,
            exclusive=False,
        )
    assert status["mode"] == "nts"
    # plain="0" exclusive="0" are passed as the trailing positional args.
    set_cmd = next(c for c in cmds if "uci set" in c)
    assert set_cmd.rstrip().endswith("0 0")


# ── CLI smoke tests ──────────────────────────────────────────────────────


def test_cli_ntp_set_invokes_configure():
    runner = CliRunner()
    with mock.patch.object(
        gl_router,
        "configure_ntp",
        return_value={
            "synchronised": True,
            "reference_id": "A29FC87B (time.cloudflare.com)",
            "leap_status": "Normal",
            "last_offset": "-1373.485 seconds",
            "mode": "plain-ntp",
            "server": "time.cloudflare.com",
            "exclusive": True,
            "sources": [],
        },
    ) as cfg:
        result = runner.invoke(cli, ["gl", "ntp", "set"])
    assert result.exit_code == 0, result.output
    assert cfg.call_count == 1
    # Default source is Cloudflare, plain NTP, exclusive.
    _, kwargs = cfg.call_args
    assert kwargs["plain"] is True and kwargs["exclusive"] is True
    assert "Synchronised" in result.output


def test_cli_ntp_status_json():
    runner = CliRunner()
    with mock.patch.object(
        gl_router,
        "ntp_status",
        return_value={"synchronised": True, "reference_id": "x", "sources": []},
    ):
        result = runner.invoke(cli, ["--json", "gl", "ntp", "status"])
    assert result.exit_code == 0, result.output
    assert '"synchronised": true' in result.output
