"""Tests for the autonomous splat-field network: `sddc splatfarm ap` (hostapd) + `mdns`.

These pin the hard contracts after the 2026-06-21 move off NetworkManager onto a hostapd +
dedicated-dnsmasq backend (NM 1.46 cannot express a 6GHz AP; hostapd can):

  * Pure config builders emit the exact hostapd/dnsmasq configs proven live on the GB10
    (6GHz OWE with op_class/HE/PMF; 5GHz open; isolated dnsmasq with DHCP + probe pins).
  * The field AP is mutually exclusive with the scribe AP (single MT7925 radio) - activation
    takes DellDemo-AP down and the iface unmanaged BEFORE bringing hostapd up, and gates the
    DHCP start on hostapd reaching `state=ENABLED`.
  * Failure is transactional: a 6GHz failure rolls back by default (no silent open downgrade)
    and only falls back to 5GHz open when --allow-open-fallback is set; a total failure rolls
    everything back (units stopped, our address removed via scoped `ip addr del`, iface
    returned to NM, scribe restored).
  * AP management is GB10-only - off-box (Mac/amd-gaming) every entrypoint no-ops cleanly.
  * The mDNS advertiser parses the coordinator fingerprint from the pod's pairing JSON and the
    service identity matches the iOS CoordinatorBrowser contract.
"""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from sddc.commands.splatfarm import ap as ap_mod
from sddc.commands.splatfarm import captive as captive_mod
from sddc.commands.splatfarm import mdns as mdns_mod


@pytest.fixture(autouse=True)
def _force_native_ap(monkeypatch):
    """Exercise the NATIVE AP implementation deterministically: with no `splatfarm` on PATH,
    `_use_splatfarm()` (the real function) returns False → native path. Without this, whether the
    CLI happens to be on PATH would change behavior. Delegation tests re-patch `_use_splatfarm`
    True; the `_use_splatfarm` unit tests re-patch `shutil.which` to a path to drive it real."""
    monkeypatch.setattr(ap_mod.shutil, "which", lambda _name: None)


def _ok(*_a, **_k):
    return subprocess.CompletedProcess(["x"], 0, "", "")


# ── Pure config builders (no hardware, no sudo) ──────────────────────────────


class TestHostapdConfBuilder:
    def test_6ghz_is_owe_with_ax_and_pmf(self) -> None:
        conf = ap_mod.build_hostapd_conf("splatfarm-field", "6g", owe=True)
        assert "ssid=splatfarm-field" in conf
        assert "channel=37" in conf
        assert "op_class=131" in conf  # 6GHz operating class
        assert "ieee80211ax=1" in conf  # 6GHz requires HE
        assert "wpa_key_mgmt=OWE" in conf  # encrypted-open
        assert "ieee80211w=2" in conf  # PMF required (mandatory on 6GHz/OWE)
        assert "ctrl_interface=/run/hostapd" in conf  # readiness probe socket
        assert "country_code=JP" in conf

    def test_6ghz_forces_owe_even_when_owe_false(self) -> None:
        # open 6GHz is disallowed → OWE is forced regardless of the flag.
        conf = ap_mod.build_hostapd_conf("splatfarm-field", "6g", owe=False)
        assert "wpa_key_mgmt=OWE" in conf

    def test_5ghz_open_omits_security_block(self) -> None:
        conf = ap_mod.build_hostapd_conf("splatfarm-field", "5g", owe=False)
        assert "channel=36" in conf
        assert "wpa=" not in conf
        assert "wpa_key_mgmt" not in conf
        assert "op_class" not in conf  # no 6GHz op_class on 5GHz
        # 5GHz ch36 runs HE80 (Wi-Fi 6): ieee80211ax=1 + VHT80 ARE expected here - only the
        # 6GHz-specific op_class is absent. (ieee80211ax is NOT a 6GHz discriminator.)
        assert "vht_oper_chwidth=1" in conf

    def test_5ghz_owe_when_requested(self) -> None:
        conf = ap_mod.build_hostapd_conf("splatfarm-field", "5g", owe=True)
        assert "wpa_key_mgmt=OWE" in conf
        assert "ieee80211w=2" in conf

    def test_field_ap_defaults_to_5ghz_ios_discoverable(self) -> None:
        # Regression (plan W4): iOS can only DISCOVER a 5GHz (or 2.4GHz) AP - a single-radio
        # 6GHz AP has no co-located RNR beacon, so the iPhone never sees it. The production
        # default MUST stay 5GHz so a frozen-env regen can't silently strand the field hub on
        # an undiscoverable 6GHz band. Pin the actual default of the public entrypoints.
        import inspect

        for fn in (ap_mod.ensure_field_ap, ap_mod.activate_field_ap):
            default = inspect.signature(fn).parameters["band"].default
            assert default == "5g", f"{fn.__name__} band default must be 5g (iOS-discoverable), got {default!r}"

    def test_unknown_band_raises(self) -> None:
        import pytest

        from sddc.output import SddcError

        with pytest.raises(SddcError):
            ap_mod.build_hostapd_conf("splatfarm-field", "2g", owe=False)


class TestDnsmasqConfBuilder:
    def test_has_dhcp_and_isolated_binding(self) -> None:
        conf = ap_mod.build_field_dnsmasq_conf()
        assert "interface=wlP9s9" in conf
        assert "bind-dynamic" in conf  # isolated - no wildcard :53 clash
        assert "listen-address=10.42.0.1" in conf
        assert "except-interface=lo" in conf
        assert "dhcp-range=10.42.0.10,10.42.0.254,255.255.255.0,12h" in conf
        assert "dhcp-option=3,10.42.0.1" in conf  # gateway
        assert "dhcp-option=6,10.42.0.1" in conf  # DNS = us

    def test_every_probe_host_pinned(self) -> None:
        conf = ap_mod.build_field_dnsmasq_conf()
        for host in captive_mod._PROBE_HOSTS:
            assert f"address=/{host}/10.42.0.1" in conf
        assert "114" not in conf  # NO forced-CNA option


# ── Lifecycle: exclusivity, readiness gating, fallback, rollback ─────────────


class _Recorder:
    """Records _nmcli + _sh calls in one ordered list so cross-helper ordering is assertable."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def nmcli(self, *args: str, sudo: bool = False):
        self.calls.append(("nmcli", *args))
        return 0, "", ""

    def sh(self, *args: str, sudo: bool = False):
        self.calls.append(args)
        return subprocess.CompletedProcess(list(args), 0, "", "")

    def index(self, *prefix: str) -> int:
        for i, c in enumerate(self.calls):
            if c[: len(prefix)] == prefix:
                return i
        raise AssertionError(f"call {prefix} not found in {self.calls}")


def _activate(rec: _Recorder, *, ready, prior_scribe_up=True, band="6g", allow_open_fallback=False):
    """Drive activate_field_ap with all hardware side-effects mocked. ``ready`` is the
    _wait_ap_ready return (bool or a side_effect list for fallback cases)."""
    with (
        patch.object(ap_mod, "ap_managed_here", return_value=True),
        patch.object(ap_mod, "hostapd_present", return_value=True),
        patch.object(ap_mod, "_con_state", return_value="activated" if prior_scribe_up else "deactivated"),
        patch.object(ap_mod, "_con_exists", return_value=True),
        patch.object(ap_mod, "_nmcli", side_effect=rec.nmcli),
        patch.object(ap_mod, "_sh", side_effect=rec.sh),
        patch.object(ap_mod, "_write_root", lambda p, c: None),
        patch.object(ap_mod, "_install_units", lambda *a, **k: None),
        patch.object(ap_mod, "_wait_ap_ready", side_effect=ready if isinstance(ready, list) else lambda *a, **k: ready),
    ):
        return ap_mod.activate_field_ap(band, allow_open_fallback=allow_open_fallback)


class TestFieldApExclusivityAndOrder:
    def test_activate_order_scribe_down_then_unmanage_then_ip_then_ap_then_dhcp(self) -> None:
        rec = _Recorder()
        ok, msg = _activate(rec, ready=True)
        assert ok, msg
        i_down = rec.index("nmcli", "con", "down", ap_mod.SCRIBE_AP_CON)
        i_unmanage = rec.index("nmcli", "dev", "set", ap_mod._AP_IFACE, "managed", "no")
        i_ip = rec.index("ip", "addr", "replace", ap_mod._AP_CIDR, "dev", ap_mod._AP_IFACE)
        i_ap = rec.index("systemctl", "restart", ap_mod._AP_UNIT)
        i_dhcp = rec.index("systemctl", "restart", ap_mod._DHCP_UNIT)
        assert i_down < i_unmanage < i_ip < i_ap < i_dhcp
        assert "6GHz" in msg and "OWE" in msg

    def test_ip_uses_replace_not_add_for_idempotency(self) -> None:
        rec = _Recorder()
        _activate(rec, ready=True)
        # `ip addr replace` survives a partial prior run (a bare `add` would EEXIST).
        assert any(c[:3] == ("ip", "addr", "replace") for c in rec.calls)
        assert not any(c[:3] == ("ip", "addr", "add") for c in rec.calls)

    def test_dhcp_not_started_until_ap_ready(self) -> None:
        # If hostapd never reaches ENABLED, DHCP must NOT start (and we fall back).
        rec = _Recorder()
        _activate(rec, ready=False, band="5g")  # 5g failing → no fallback band, total failure
        assert not any(c[:3] == ("systemctl", "restart", ap_mod._DHCP_UNIT) for c in rec.calls)


class TestFieldApFallbackAndRollback:
    def test_6ghz_failure_falls_back_to_5ghz_open_when_opted_in(self) -> None:
        rec = _Recorder()
        # 6GHz wait fails, 5GHz wait succeeds - but ONLY because the operator opted in.
        ok, msg = _activate(rec, ready=[False, True], allow_open_fallback=True)
        assert ok is False  # DEGRADED is reported as not-fully-ok
        assert "DEGRADED" in msg and "5GHz" in msg

    def test_6ghz_failure_rolls_back_by_default_no_open_downgrade(self) -> None:
        # WITHOUT --allow-open-fallback a 6GHz failure must roll back, NOT silently stand up
        # an unencrypted 5GHz BSS. ready=[False, ...] - but the 5GHz bring-up must never run.
        rec = _Recorder()
        ok, msg = _activate(rec, ready=[False, True])  # 5g would succeed IF it were attempted
        assert ok is False
        assert "rolled back" in msg and "allow-open-fallback" in msg
        # The 5GHz-open BSS was never brought up (no DHCP unit restart after the 6GHz failure),
        # and the radio was handed back to NM with the scribe restored.
        assert not any(c[:3] == ("systemctl", "restart", ap_mod._DHCP_UNIT) for c in rec.calls)
        assert ("nmcli", "con", "up", ap_mod.SCRIBE_AP_CON) in rec.calls

    def test_total_failure_rolls_back_and_restores_scribe(self) -> None:
        rec = _Recorder()
        # Opt into the open fallback, but make BOTH bands fail → total rollback.
        ok, msg = _activate(rec, ready=False, allow_open_fallback=True)
        assert ok is False
        assert "rolled back" in msg
        # rollback: ONLY our managed address removed (scoped del, not flush), iface handed
        # back to NM, scribe restored.
        assert any(c[:3] == ("ip", "addr", "del") for c in rec.calls)
        assert not any(c[:3] == ("ip", "addr", "flush") for c in rec.calls)
        assert ("nmcli", "dev", "set", ap_mod._AP_IFACE, "managed", "yes") in rec.calls
        assert ("nmcli", "con", "up", ap_mod.SCRIBE_AP_CON) in rec.calls
        # The PERSISTENT unmanaged rule must go BEFORE the device is re-managed, and
        # autoconnect must come back BEFORE the scribe AP is raised: without either, the
        # DellDemo-AP restore fails against an unmanaged device and the box ends up with
        # NO hotspot at all (the exact splat-switch outage this pins).
        i_rm_rule = rec.index("rm", "-f", str(ap_mod._NM_UNMANAGED_CONF))
        i_managed = rec.index("nmcli", "dev", "set", ap_mod._AP_IFACE, "managed", "yes")
        i_auto = rec.index("nmcli", "con", "modify", ap_mod.SCRIBE_AP_CON, "connection.autoconnect", "yes")
        i_up = rec.index("nmcli", "con", "up", ap_mod.SCRIBE_AP_CON)
        assert i_rm_rule < i_managed and i_auto < i_up

    def test_activate_noop_off_box(self) -> None:
        with patch.object(ap_mod, "ap_managed_here", return_value=False):
            ok, msg = ap_mod.activate_field_ap("6g")
        assert ok and "skip" in msg

    def test_activate_fails_clearly_without_hostapd(self) -> None:
        with (
            patch.object(ap_mod, "ap_managed_here", return_value=True),
            patch.object(ap_mod, "hostapd_present", return_value=False),
        ):
            ok, msg = ap_mod.activate_field_ap("6g")
        assert ok is False and "hostapd not installed" in msg


class TestFieldApDeactivate:
    def test_deactivate_stops_units_flushes_and_returns_to_nm(self) -> None:
        rec = _Recorder()
        with (
            patch.object(ap_mod, "ap_managed_here", return_value=True),
            patch.object(ap_mod, "_sh", side_effect=rec.sh),
        ):
            ok, msg = ap_mod.deactivate_field_ap()
        assert ok
        assert any(c[:2] == ("systemctl", "stop") for c in rec.calls)
        # Scoped teardown: remove only our managed gateway address, never a blanket flush.
        assert any(c[:3] == ("ip", "addr", "del") for c in rec.calls)
        assert not any(c[:3] == ("ip", "addr", "flush") for c in rec.calls)
        assert ("nmcli", "dev", "set", ap_mod._AP_IFACE, "managed", "yes") in rec.calls

    def test_deactivate_noop_off_box(self) -> None:
        with patch.object(ap_mod, "ap_managed_here", return_value=False):
            ok, msg = ap_mod.deactivate_field_ap()
        assert ok and "skip" in msg


class TestFieldApSsid:
    def test_ssid_reads_generated_hostapd_conf(self, tmp_path) -> None:
        conf = tmp_path / "splatfarm-field.conf"
        conf.write_text("interface=wlP9s9\nssid=my-field\nchannel=37\n")
        with patch.object(ap_mod, "_HOSTAPD_CONF", conf):
            assert ap_mod.field_ap_ssid() == "my-field"

    def test_ssid_none_off_box_without_conf(self, tmp_path) -> None:
        with (
            patch.object(ap_mod, "_HOSTAPD_CONF", tmp_path / "absent.conf"),
            patch.object(ap_mod, "ap_managed_here", return_value=False),
        ):
            assert ap_mod.field_ap_ssid() is None


# ── Home profile (amd AX210, LAR-patched hostapd, 5GHz, no scribe/NM) ─────────


class TestHomeProfile:
    def test_home_hostapd_conf_is_5ghz_owe_with_noscan_on_wlp8s0(self) -> None:
        conf = ap_mod.build_hostapd_conf(ap_mod.HOME_PROFILE.ssid, "5g", owe=True, profile=ap_mod.HOME_PROFILE)
        assert "interface=wlp8s0" in conf
        assert "ssid=splatfarm-home" in conf
        assert "channel=36" in conf  # W52 non-DFS (valid in JP)
        assert "noscan=1" in conf  # LAR: keep the primed regdomain through AP entry
        assert "wpa_key_mgmt=OWE" in conf
        assert "country_code=JP" in conf

    def test_field_conf_has_no_noscan(self) -> None:
        # Regression: noscan is a LAR-only (AX210) workaround - it must NOT leak into the field
        # (MT7925) config, which never needed it.
        conf = ap_mod.build_hostapd_conf("splatfarm-field", "5g", owe=True)
        assert "noscan" not in conf

    def test_home_dnsmasq_is_off_the_k3s_pod_cidr(self) -> None:
        conf = ap_mod.build_dnsmasq_conf(ap_mod.HOME_PROFILE)
        assert "interface=wlp8s0" in conf
        assert "listen-address=192.168.42.1" in conf
        assert "dhcp-range=192.168.42.10,192.168.42.254,255.255.255.0,12h" in conf
        # MUST avoid amd's k3s pod CIDR 10.42.0.0/16 (cni0 = 10.42.0.1) or kube-router drops clients.
        assert "10.42.0" not in conf

    def test_profile_for_iface_selects_by_present_interface(self) -> None:
        def only(iface_name):
            return lambda self: str(self).endswith(iface_name)

        with patch.object(ap_mod.Path, "exists", only("wlp8s0")):
            assert ap_mod.profile_for_iface() is ap_mod.HOME_PROFILE
        with patch.object(ap_mod.Path, "exists", only("wlP9s9")):
            assert ap_mod.profile_for_iface() is ap_mod.FIELD_PROFILE
        with patch.object(ap_mod.Path, "exists", lambda self: False):
            assert ap_mod.profile_for_iface() is None

    def test_home_activate_uses_no_nmcli_and_no_scribe(self) -> None:
        # amd has no NetworkManager and no meeting-scribe → the home path must never call nmcli.
        nmcli_calls: list[tuple[str, ...]] = []
        with (
            patch.object(ap_mod, "home_ap_managed_here", return_value=True),
            patch.object(ap_mod, "hostapd_present", return_value=True),
            patch.object(ap_mod, "_nmcli", side_effect=lambda *a, **k: nmcli_calls.append(a) or (0, "", "")),
            patch.object(ap_mod, "_bring_up_band", return_value=True) as bub,
        ):
            ok, msg = ap_mod.activate_home_ap()
        assert ok, msg
        assert "splatfarm-home" in msg and "5GHz" in msg and "OWE" in msg
        assert nmcli_calls == []  # never touches NetworkManager
        assert bub.call_args.kwargs["profile"] is ap_mod.HOME_PROFILE

    def test_home_activate_errors_without_lar_hostapd(self) -> None:
        with (
            patch.object(ap_mod, "home_ap_managed_here", return_value=True),
            patch.object(ap_mod, "lar_hostapd_present", return_value=False),
        ):
            ok, msg = ap_mod.activate_home_ap()
        assert ok is False and "build-lar-hostapd" in msg

    def test_home_activate_noop_off_box(self) -> None:
        with patch.object(ap_mod, "home_ap_managed_here", return_value=False):
            ok, msg = ap_mod.activate_home_ap()
        assert ok and "skip" in msg


# ── Captive: only the :80 responder + meeting-scribe handoff now ─────────────


class TestOfflineCaptive:
    def test_managed_here_false_off_box(self) -> None:
        with patch.object(captive_mod.Path, "exists", return_value=False):
            assert captive_mod.captive_managed_here() is False

    def test_apple_probe_host_is_pinned(self) -> None:
        assert "captive.apple.com" in captive_mod._PROBE_HOSTS

    def test_start_is_noop_off_box(self) -> None:
        with patch.object(captive_mod, "captive_managed_here", return_value=False):
            ok, msg = captive_mod.start_captive()
        assert ok and "skip" in msg

    def test_start_suspends_scribe_net_and_starts_responder(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_sh(*args, sudo=False):
            calls.append(args)
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with (
            patch.object(captive_mod, "captive_managed_here", return_value=True),
            patch.object(captive_mod, "_sh", side_effect=fake_sh),
            patch.object(captive_mod, "install_unit", lambda: None),
            patch.object(ap_mod, "set_radio_claimed") as claim,
        ):
            ok, _ = captive_mod.start_captive()
        assert ok
        # meeting-scribe-net (the user login-portal daemon) is stopped to free :80
        assert any(a[:2] == ("systemctl", "--user") and "stop" in a for a in calls)
        # the radio is CLAIMED before the responder starts, so the gated unit
        # (ConditionPathExists) passes and meeting-scribe stands down
        claim.assert_called_once_with(True)
        # our success responder is (re)started
        assert any(a[:2] == ("systemctl", "restart") and "splatfarm-captive.service" in a for a in calls)

    def test_stop_restores_scribe_net(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_sh(*args, sudo=False):
            calls.append(args)
            return subprocess.CompletedProcess(list(args), 0, "", "")

        with (
            patch.object(captive_mod, "captive_managed_here", return_value=True),
            patch.object(captive_mod, "_sh", side_effect=fake_sh),
            patch.object(ap_mod, "set_radio_claimed") as claim,
        ):
            ok, _ = captive_mod.stop_captive()
        assert ok
        assert any(a[:2] == ("systemctl", "stop") and "splatfarm-captive.service" in a for a in calls)
        # the radio claim is RELEASED before meeting-scribe restarts, else its units
        # ExecCondition-skip on the still-present flag and never come back
        claim.assert_called_once_with(False)
        assert any(a[:2] == ("systemctl", "--user") and "start" in a for a in calls)

    def test_radio_claimed_flag_matches_ap(self) -> None:
        # The captive unit's ConditionPathExists gate must reference the exact same flag
        # path that ap.py sets/clears, or the gate and the claim drift apart.
        assert captive_mod._RADIO_CLAIMED_FLAG == ap_mod._RADIO_CLAIMED_FLAG

    def test_install_unit_is_gated_and_not_boot_enabled(self) -> None:
        # The unit must NOT autostart at boot (no [Install]/WantedBy, and it is `disable`d),
        # and must carry the radio-claim ConditionPathExists gate. This is the boot-race fix:
        # an enabled, ungated splatfarm-captive raced meeting-scribe-net for 10.42.0.1:80.
        written: dict[str, str] = {}
        calls: list[tuple[str, ...]] = []

        def fake_sh(*args, sudo=False):
            calls.append(args)
            return subprocess.CompletedProcess(list(args), 0, "/usr/local/bin/sddc\n", "")

        with (
            patch.object(captive_mod, "_write_root", lambda path, content: written.update(unit=content)),
            patch.object(captive_mod, "_sh", side_effect=fake_sh),
        ):
            captive_mod.install_unit()

        unit = written["unit"]
        assert f"ConditionPathExists={captive_mod._RADIO_CLAIMED_FLAG}" in unit
        assert "[Install]" not in unit
        assert "WantedBy=" not in unit
        # remediates pre-fix boxes: actively disabled, never enabled
        assert any(a[:3] == ("systemctl", "disable", "splatfarm-captive.service") for a in calls)
        assert not any("enable" in a for a in calls)


class TestModeNetworkHandoff:
    def test_handoff_noop_when_not_ap_managed(self) -> None:
        from sddc.commands.k3s import mode as mode_mod

        with (
            patch.object(ap_mod, "ap_managed_here", return_value=False),
            patch.object(ap_mod, "activate_field_ap") as act,
            patch.object(mdns_mod, "start_advertiser") as start,
        ):
            mode_mod._network_handoff("splat")
        act.assert_not_called()
        start.assert_not_called()

    def test_splat_handoff_requests_5ghz(self) -> None:
        # The GB10 mode-splat handoff activates the field AP on 5GHz: a standalone 6GHz AP is
        # undiscoverable by Apple (no co-located RNR anchor on the single MT7925) and the MT7925
        # clamps 6GHz AP txpower, so 5GHz ch.36 is the working band.
        from sddc.commands.k3s import mode as mode_mod

        with (
            patch.object(ap_mod, "ap_managed_here", return_value=True),
            patch.object(captive_mod, "start_captive", return_value=(True, "ok")),
            patch.object(ap_mod, "activate_field_ap", return_value=(True, "ok")) as act,
            patch.object(mdns_mod, "start_advertiser", return_value=(True, "ok")),
        ):
            mode_mod._network_handoff("splat")
        act.assert_called_once_with("5g")


class TestMdnsAdvertiser:
    def test_service_identity_matches_ios_contract(self) -> None:
        assert mdns_mod._SERVICE_TYPE == "_splathaus._tcp"
        assert mdns_mod._COORD_PORT == 8443

    def test_fingerprint_parsed_from_pod_pairing_json(self) -> None:
        payload = '{"v":1,"hosts":["10.42.0.1"],"port":8443,"fp":"abc123def456"}'

        class R:
            returncode = 0
            stdout = "some banner\n" + payload + "\n"
            stderr = ""

        with (
            patch.object(mdns_mod, "_pod_name", return_value="splatfarm-x"),
            patch.object(mdns_mod, "_kubectl", return_value=R()),
        ):
            assert mdns_mod.coordinator_fingerprint() == "abc123def456"

    def test_fingerprint_none_when_pod_down(self) -> None:
        with patch.object(mdns_mod, "_pod_name", return_value=None):
            assert mdns_mod.coordinator_fingerprint() is None

    def test_stop_advertiser_noop_when_unit_absent(self, tmp_path) -> None:
        with patch.object(mdns_mod, "_UNIT_PATH", tmp_path / "absent.service"):
            ok, msg = mdns_mod.stop_advertiser()
        assert ok and "not installed" in msg


# ── splatfarm-CLI delegation (full-migration shell-out) ──────────────────────


class TestSplatfarmDelegation:
    def test_activate_delegates_to_splatfarm_up(self) -> None:
        with (
            patch.object(ap_mod, "_use_splatfarm", return_value=True),
            patch.object(ap_mod, "_sf_ap", return_value=(True, "ok")) as sf,
        ):
            ok, _ = ap_mod.activate_field_ap("6g", allow_open_fallback=True)
        assert ok
        sf.assert_called_once_with("up", "--band", "6g", "--allow-open-fallback")

    def test_activate_open_passes_flag(self) -> None:
        with (
            patch.object(ap_mod, "_use_splatfarm", return_value=True),
            patch.object(ap_mod, "_sf_ap", return_value=(True, "ok")) as sf,
        ):
            ap_mod.activate_field_ap("5g", owe=False)
        sf.assert_called_once_with("up", "--band", "5g", "--open")

    def test_deactivate_and_restore_delegate_to_down(self) -> None:
        with (
            patch.object(ap_mod, "_use_splatfarm", return_value=True),
            patch.object(ap_mod, "_sf_ap", return_value=(True, "splatfarm-field: deactivated")) as sf,
        ):
            ok_d, _ = ap_mod.deactivate_field_ap()
            ok_r, msg_r = ap_mod.restore_scribe_ap()
        assert ok_d and ok_r
        assert sf.call_args_list == [(("down",),), (("down",),)]
        assert ap_mod.SCRIBE_AP_CON in msg_r

    def test_use_splatfarm_false_without_binary(self) -> None:
        with patch.object(ap_mod.shutil, "which", return_value=None):
            assert ap_mod._use_splatfarm() is False

    def test_use_splatfarm_env_escape_forces_native(self, monkeypatch) -> None:
        monkeypatch.setenv("BMAT_SPLATFARM_AP_NATIVE", "1")
        with patch.object(ap_mod.shutil, "which", return_value="/usr/local/bin/splatfarm"):
            assert ap_mod._use_splatfarm() is False

    def test_use_splatfarm_true_when_cli_responsive(self) -> None:
        with (
            patch.object(ap_mod.shutil, "which", return_value="/usr/local/bin/splatfarm"),
            patch.object(ap_mod.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0, b"", b"")),
        ):
            assert ap_mod._use_splatfarm() is True

    def test_use_splatfarm_false_on_timeout(self) -> None:
        with (
            patch.object(ap_mod.shutil, "which", return_value="/usr/local/bin/splatfarm"),
            patch.object(ap_mod.subprocess, "run", side_effect=subprocess.TimeoutExpired("splatfarm", 10)),
        ):
            assert ap_mod._use_splatfarm() is False

    def test_sf_ap_treats_degraded_as_ok(self) -> None:
        cp = subprocess.CompletedProcess(["x"], 1, "splatfarm-field: 5GHz · OPEN active (DEGRADED)", "")
        with (
            patch.object(ap_mod, "_splatfarm_cli", return_value="/usr/local/bin/splatfarm"),
            patch.object(ap_mod.subprocess, "run", return_value=cp),
        ):
            ok, msg = ap_mod._sf_ap("up", "--band", "6g")
        assert ok and "DEGRADED" in msg
