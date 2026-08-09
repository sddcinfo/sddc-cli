"""Tests for `sddc gl status` / `gl reboot` / `gl repeater apply`.

The SSH layer (`gl_router._run` / `run_remote`) and the wait/poll sleeps are
mocked, so nothing touches a real router.
"""

from __future__ import annotations

from unittest import mock

from click.testing import CliRunner

from sddc.cli import cli
from sddc.tools import gl_router

# ── samples captured from a live GL-BE10000 (firmware 4.8.4) ─────────────

IWINFO_ASSOCIATED = """\
apclii0   ESSID: "DellEfficiency_Guest"
          Access Point: AA:7D:F1:F0:14:14
          Mode: Client  Channel: 112 (5.560 GHz)  HT Mode: HT40
          Signal: -69 dBm  Noise: -92 dBm
          Bit Rate: 688.2 MBit/s
          Type: nl80211  HW Mode(s): 802.11ac/ax/n
"""

IWINFO_DOWN = """\
apclii0   ESSID: unknown
          Access Point: 00:00:00:00:00:00
          Mode: Client  Channel: unknown
          Signal: unknown  Bit Rate: unknown
"""

WG_UP = """\
interface: wgclient1
  public key: gCJLhf5qcgZ/rDW7EMtO5gMt9RUNnlUmmyxgX3e/GXc=
  listening port: 40812
peer: bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=
  endpoint: 162.159.192.1:2408
  latest handshake: 26 seconds ago
  transfer: 273.50 MiB received, 85.45 MiB sent
"""

WG_DOWN = """\
interface: wgclient1
  public key: gCJLhf5qcgZ/rDW7EMtO5gMt9RUNnlUmmyxgX3e/GXc=
peer: bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo=
  endpoint: 162.159.192.1:2408
"""

TRACKING = """\
Reference ID    : A29FC87B (time.cloudflare.com)
Stratum         : 4
Last offset     : +0.000538841 seconds
Leap status     : Normal
"""

SYSINFO = "fw=4.8.4\nmodel=be10000\nuptime=7080.42\nclients=3\n"


# ── parser unit tests ────────────────────────────────────────────────────


def test_parse_iwinfo_associated():
    u = gl_router.parse_iwinfo(IWINFO_ASSOCIATED)
    assert u["essid"] == "DellEfficiency_Guest"
    assert u["bssid"] == "AA:7D:F1:F0:14:14"
    assert u["channel"] == 112
    assert u["signal_dbm"] == -69
    assert u["bitrate_mbps"] == 688.2


def test_parse_iwinfo_down_is_none_not_crash():
    u = gl_router.parse_iwinfo(IWINFO_DOWN)
    assert u["essid"] is None
    assert u["bssid"] == "00:00:00:00:00:00"
    assert u["bitrate_mbps"] is None


def test_parse_wg_up_and_down():
    up = gl_router.parse_wg(WG_UP)
    assert up["up"] is True
    assert up["endpoint"] == "162.159.192.1:2408"
    assert up["latest_handshake"] == "26 seconds ago"
    assert "273.50 MiB received" in up["transfer"]
    down = gl_router.parse_wg(WG_DOWN)
    assert down["up"] is False
    assert down["latest_handshake"] is None


def test_fmt_uptime():
    assert gl_router._fmt_uptime("7080.42") == "1h 58m"
    assert gl_router._fmt_uptime("90061") == "1d 1h 1m"
    assert gl_router._fmt_uptime("45") == "0m"
    assert gl_router._fmt_uptime("nope") is None


# ── device_status orchestration ──────────────────────────────────────────


def _status_run(host, user, key, cmd, *, check=True, timeout=45):
    if "glversion" in cmd:
        return SYSINFO
    if "iwinfo" in cmd:
        return IWINFO_ASSOCIATED
    if "wg show" in cmd:
        return WG_UP
    if "chronyc tracking" in cmd:
        return TRACKING
    return ""


def test_device_status_composes_all_sections():
    with mock.patch.object(gl_router, "_run", side_effect=_status_run):
        s = gl_router.device_status("192.168.8.1", "root", "/key")
    assert s["firmware"] == "4.8.4"
    assert s["model"] == "be10000"
    assert s["uptime"] == "1h 58m"
    assert s["clients"] == 3
    assert s["uplink"]["bssid"] == "AA:7D:F1:F0:14:14"
    assert s["warp"]["up"] is True
    assert s["ntp"]["synchronised"] is True
    assert "time.cloudflare.com" in s["ntp"]["reference_id"]


# ── reboot ───────────────────────────────────────────────────────────────


def test_reboot_no_wait_does_not_poll():
    with (
        mock.patch.object(gl_router, "run_remote", return_value=(0, "", "")) as rr,
        mock.patch.object(gl_router, "is_reachable") as reach,
        mock.patch.object(gl_router.time, "sleep"),
    ):
        result = gl_router.reboot("192.168.8.1", "root", "/key", wait=False)
    assert result == {"rebooted": True, "waited": False, "back_online": None}
    reach.assert_not_called()
    # The reboot command was issued.
    assert any("reboot" in c.args[3] for c in rr.call_args_list)


def test_reboot_wait_returns_when_back_online():
    # Unreachable for the first two probes, then back.
    reach_seq = iter([False, False, True])
    with (
        mock.patch.object(gl_router, "run_remote", return_value=(0, "", "")),
        mock.patch.object(gl_router, "is_reachable", side_effect=lambda *a, **k: next(reach_seq)),
        mock.patch.object(gl_router.time, "sleep"),
        mock.patch.object(gl_router.time, "monotonic", side_effect=[0, 1, 2, 3, 4]),
    ):
        result = gl_router.reboot("192.168.8.1", "root", "/key", wait=True, timeout=100)
    assert result["back_online"] is True


def test_reboot_wait_times_out():
    with (
        mock.patch.object(gl_router, "run_remote", return_value=(0, "", "")),
        mock.patch.object(gl_router, "is_reachable", return_value=False),
        mock.patch.object(gl_router.time, "sleep"),
        mock.patch.object(gl_router.time, "monotonic", side_effect=[0, 1, 2, 999]),
    ):
        result = gl_router.reboot("192.168.8.1", "root", "/key", wait=True, timeout=100)
    assert result["back_online"] is False


def test_reboot_swallows_connection_drop():
    with (
        mock.patch.object(gl_router, "run_remote", side_effect=OSError("connection closed")),
        mock.patch.object(gl_router.time, "sleep"),
    ):
        result = gl_router.reboot("192.168.8.1", "root", "/key", wait=False)
    assert result["rebooted"] is True


# ── repeater apply ───────────────────────────────────────────────────────


def test_apply_repeater_defaults_safe_knobs_only():
    cmds = []

    def fake_run(host, user, key, cmd, *, check=True, timeout=45):
        cmds.append(cmd)
        return "wifi_changed=0 sqm_changed=1 sqm_section=eth1"

    with mock.patch.object(gl_router, "_run", side_effect=fake_run):
        result = gl_router.apply_repeater_config("192.168.8.1", "root", "/key")
    assert result == {"wifi_changed": "0", "sqm_changed": "1", "sqm_section": "eth1"}
    script = cmds[0]
    # Default args: sqm=25000, disable5g=1, no bssid, no channel → trailing "1 ".
    assert "25000" in script
    assert "rai0.disabled" in script


def test_apply_repeater_with_pins_passes_args():
    cmds = []

    def fake_run(host, user, key, cmd, *, check=True, timeout=45):
        cmds.append(cmd)
        return "wifi_changed=1 sqm_changed=0 sqm_section=eth1"

    with mock.patch.object(gl_router, "_run", side_effect=fake_run):
        gl_router.apply_repeater_config(
            "192.168.8.1",
            "root",
            "/key",
            sqm_cap=25000,
            bssid="CC:DB:93:C0:7C:8C",
            channel=120,
        )
    script = cmds[0]
    assert "CC:DB:93:C0:7C:8C" in script
    assert script.rstrip().endswith("120")


# ── CLI smoke tests ──────────────────────────────────────────────────────


def test_cli_status_json():
    runner = CliRunner()
    with mock.patch.object(
        gl_router,
        "device_status",
        return_value={"firmware": "4.8.4", "uplink": {}, "warp": {}, "ntp": {}},
    ):
        result = runner.invoke(cli, ["--json", "gl", "status"])
    assert result.exit_code == 0, result.output
    assert '"firmware": "4.8.4"' in result.output


def test_cli_reboot_requires_confirmation():
    runner = CliRunner()
    with mock.patch.object(gl_router, "reboot") as rb:
        # Decline the confirmation prompt → abort, reboot never called.
        result = runner.invoke(cli, ["gl", "reboot"], input="n\n")
    assert result.exit_code != 0
    rb.assert_not_called()


def test_cli_reboot_yes_skips_prompt():
    runner = CliRunner()
    with mock.patch.object(
        gl_router,
        "reboot",
        return_value={"rebooted": True, "waited": False, "back_online": None},
    ) as rb:
        result = runner.invoke(cli, ["gl", "reboot", "--yes"])
    assert result.exit_code == 0, result.output
    rb.assert_called_once()


def test_cli_repeater_apply():
    runner = CliRunner()
    with mock.patch.object(
        gl_router,
        "apply_repeater_config",
        return_value={"wifi_changed": "0", "sqm_changed": "1", "sqm_section": "eth1"},
    ) as ap:
        result = runner.invoke(cli, ["gl", "repeater", "apply"])
    assert result.exit_code == 0, result.output
    ap.assert_called_once()
    _, kwargs = ap.call_args
    assert kwargs["disable_5g_ap"] is True and kwargs["sqm_cap"] == 25000
    assert "applied" in result.output
